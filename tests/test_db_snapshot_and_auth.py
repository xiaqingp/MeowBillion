import concurrent.futures
import os
import sqlite3
import tempfile
import unittest
import warnings
from datetime import datetime, timedelta, timezone

import auth
import cache as app_cache
import database
from server import app


class DbSnapshotAndAuthDedupTests(unittest.TestCase):
    def setUp(self):
        self.original_db = database.DB_FILE
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        database.DB_FILE = os.path.join(self.tmpdir.name, "finance.db")
        app_cache.clear_all()
        database.init_db()
        app.config.update(TESTING=True, SECRET_KEY="test-db-snapshot")
        conn = database.get_db()
        try:
            self.user_id = auth.create_user(conn, "snap@example.com", "password123", "Snap User", "admin")
            conn.execute(
                """
                INSERT INTO accounts (account_id, user_id, name, type, balance_current, institution_name, active)
                VALUES ('acc-1', ?, 'Checking', 'depository', 1000.0, 'Bank A', 1)
                """,
                (self.user_id,),
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        app_cache.clear_all()
        database.DB_FILE = self.original_db
        self.tmpdir.cleanup()

    def test_read_snapshot_pins_consistent_wal_view_across_concurrent_write(self):
        with database.read_snapshot() as snap_conn:
            before = snap_conn.execute(
                "SELECT balance_current FROM accounts WHERE account_id = 'acc-1'"
            ).fetchone()["balance_current"]
            self.assertEqual(before, 1000.0)

            # External writer commits a new balance while snapshot is open
            ext = sqlite3.connect(database.DB_FILE, timeout=30.0)
            try:
                ext.execute("UPDATE accounts SET balance_current = 2500.0 WHERE account_id = 'acc-1'")
                ext.commit()
            finally:
                ext.close()

            # Same snapshot MUST still see 1000.0 (WAL snapshot isolation)
            still_before = snap_conn.execute(
                "SELECT balance_current FROM accounts WHERE account_id = 'acc-1'"
            ).fetchone()["balance_current"]
            self.assertEqual(still_before, 1000.0)

        # Next snapshot sees the committed 2500.0
        with database.read_snapshot() as next_conn:
            after = next_conn.execute(
                "SELECT balance_current FROM accounts WHERE account_id = 'acc-1'"
            ).fetchone()["balance_current"]
            self.assertEqual(after, 2500.0)

    def test_request_db_is_reused_within_context_and_closed_cleanly_on_teardown(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with app.app_context():
                c1 = database.get_request_db()
                c2 = database.get_request_db()
                self.assertIs(c1, c2)
                with database.read_snapshot() as snap:
                    self.assertIs(snap, c1)
                    val = snap.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                    self.assertEqual(val, 1)
                self.assertFalse(c1.in_transaction)
            # After exiting app_context, connection must be closed
            with self.assertRaises(sqlite3.ProgrammingError):
                c1.execute("SELECT 1")

        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_concurrent_mobile_auth_deduplicates_last_used_at_updates(self):
        client = app.test_client()
        login_res = client.post(
            "/api/auth/mobile/login",
            json={"email": "snap@example.com", "password": "password123", "device_name": "Phone"},
        )
        self.assertEqual(login_res.status_code, 200)
        token = login_res.get_json()["access_token"]

        # Backdate last_used_at beyond the 10-minute throttle window
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        conn = database.get_db()
        try:
            conn.execute("UPDATE mobile_session_tokens SET last_used_at = ?", (stale_ts,))
            conn.commit()
        finally:
            conn.close()

        update_count = 0
        orig_execute = database._InstrumentedCursor.execute

        def spy_execute(cursor_self, sql, parameters=()):
            nonlocal update_count
            if "UPDATE mobile_session_tokens SET last_used_at" in sql:
                update_count += 1
            return orig_execute(cursor_self, sql, parameters)

        database._InstrumentedCursor.execute = spy_execute
        try:
            def call_auth(_):
                with app.app_context():
                    res = auth.authenticate_mobile_token(f"Bearer {token}")
                    return res["user_id"] if res else None

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                results = list(ex.map(call_auth, range(6)))
        finally:
            database._InstrumentedCursor.execute = orig_execute

        self.assertEqual(results, [self.user_id] * 6)
        self.assertEqual(update_count, 1, f"Expected at most 1 concurrent last_used_at UPDATE, saw {update_count}")

    def test_cold_overview_endpoints_use_single_db_connection_without_leaks(self):
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user_id"] = self.user_id

        endpoints = [
            "/api/allocation_accounts",
            "/api/allocation_history",
            "/api/monthly_analysis",
            "/api/monthly_analysis?current_month_only=1&month=2026-12",
            "/api/reimbursement_summary",
        ]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            for ep in endpoints:
                app_cache.clear_all()
                with self.assertLogs("meowbillion.perf", level="INFO") as captured:
                    res = client.get(ep)
                self.assertEqual(res.status_code, 200, f"{ep} failed: {res.data}")
                log_line = captured.output[-1]
                self.assertIn("db_conn=1 ", log_line, f"{ep} opened multiple DB connections: {log_line}")

        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])


if __name__ == "__main__":
    unittest.main()
