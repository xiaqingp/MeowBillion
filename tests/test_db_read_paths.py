import hashlib
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import auth
import database
import routes_config
import routes_plaid
from server import app


class DbReadPathTests(unittest.TestCase):
    def setUp(self):
        self.original_db = database.DB_FILE
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        database.DB_FILE = os.path.join(self.tmpdir.name, "finance.db")
        database.init_db()
        app.config.update(TESTING=True, SECRET_KEY="test-db-read-paths")
        self.client = app.test_client()
        conn = database.get_db()
        try:
            self.user_id = auth.create_user(conn, "perf@example.com", "password123", "Perf", "admin")
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        database.DB_FILE = self.original_db
        self.tmpdir.cleanup()

    def test_init_db_sets_wal_once_and_get_db_avoids_per_connection_pragma(self):
        conn = database.get_db()
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")
        finally:
            conn.close()

        traced = []
        original_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            c = original_connect(*args, **kwargs)
            c.set_trace_callback(traced.append)
            return c

        sqlite3.connect = tracing_connect
        try:
            conn = database.get_db()
            try:
                conn.execute("SELECT 1").fetchone()
            finally:
                conn.close()
        finally:
            sqlite3.connect = original_connect

        self.assertFalse(
            any("journal_mode" in sql.lower() for sql in traced),
            f"get_db() should not execute PRAGMA journal_mode per connection: {traced}",
        )

    def test_config_and_allocation_override_reads_avoid_ddl_when_tables_exist(self):
        # Prime the user's config rows once so subsequent reads hit existing data.
        with app.test_request_context():
            with self.client.session_transaction() as sess:
                sess["user_id"] = self.user_id
        self.client.get("/api/config/categories")
        self.client.get("/api/config/analysis_rules")

        traced = []
        original_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            c = original_connect(*args, **kwargs)
            c.set_trace_callback(traced.append)
            return c

        sqlite3.connect = tracing_connect
        try:
            self.assertEqual(self.client.get("/api/config/categories").status_code, 200)
            self.assertEqual(self.client.get("/api/config/analysis_rules").status_code, 200)
            overrides = routes_plaid.load_allocation_overrides(user_id=self.user_id)
            self.assertEqual(overrides, {})
        finally:
            sqlite3.connect = original_connect

        ddl_statements = [sql for sql in traced if "create table" in sql.lower()]
        self.assertEqual(ddl_statements, [], f"Read paths executed DDL: {ddl_statements}")

    def test_config_and_override_reads_recover_when_table_is_missing(self):
        bare_db = os.path.join(self.tmpdir.name, "bare.db")
        database.DB_FILE = bare_db

        self.assertEqual(routes_plaid.load_allocation_overrides(user_id=self.user_id), {})
        cfg = routes_config.load_categories_config_from_db(user_id=self.user_id)
        self.assertIn("categories", cfg)

    def test_default_config_get_requests_are_pure_reads_without_db_writes(self):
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
            cat_res = self.client.get("/api/config/categories")
            rules_res = self.client.get("/api/config/analysis_rules")
        finally:
            sqlite3.connect = original_connect

        self.assertEqual(cat_res.status_code, 200)
        self.assertEqual(rules_res.status_code, 200)
        writes = [
            sql for sql in traced
            if any(kw in sql.lower() for kw in ("insert ", "update ", "delete ", "create table"))
        ]
        self.assertEqual(writes, [], f"GET config endpoints must not write to SQLite: {writes}")

    def test_mobile_token_auth_throttles_last_used_at_writes(self):
        login_res = self.client.post(
            "/api/auth/mobile/login",
            json={"email": "perf@example.com", "password": "password123", "device_name": "Pixel"},
        )
        self.assertEqual(login_res.status_code, 200)
        token = login_res.get_json()["access_token"]
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()

        traced = []
        original_connect = sqlite3.connect

        def tracing_connect(*args, **kwargs):
            c = original_connect(*args, **kwargs)
            c.set_trace_callback(traced.append)
            return c

        # Fresh token: authenticating immediately should NOT write last_used_at.
        sqlite3.connect = tracing_connect
        try:
            session_info = auth.authenticate_mobile_token(f"Bearer {token}")
        finally:
            sqlite3.connect = original_connect

        self.assertIsNotNone(session_info)
        self.assertEqual(session_info["user_id"], self.user_id)
        self.assertFalse(
            any("update mobile_session_tokens" in sql.lower() for sql in traced),
            f"Fresh mobile token should not trigger UPDATE: {traced}",
        )

        # Backdate last_used_at past the throttle interval: next auth MUST update it.
        stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=auth.MOBILE_LAST_USED_UPDATE_INTERVAL_SECONDS + 30)).isoformat()
        conn = database.get_db()
        try:
            conn.execute(
                "UPDATE mobile_session_tokens SET last_used_at = ? WHERE token_hash = ?",
                (stale_ts, token_hash),
            )
            conn.commit()
        finally:
            conn.close()

        traced.clear()
        sqlite3.connect = tracing_connect
        try:
            session_info = auth.authenticate_mobile_token(f"Bearer {token}")
        finally:
            sqlite3.connect = original_connect

        self.assertIsNotNone(session_info)
        self.assertTrue(
            any("update mobile_session_tokens" in sql.lower() for sql in traced),
            "Stale last_used_at should be refreshed once the throttle interval elapses",
        )
        conn = database.get_db()
        try:
            updated_ts = conn.execute(
                "SELECT last_used_at FROM mobile_session_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()["last_used_at"]
        finally:
            conn.close()
        self.assertGreater(updated_ts, stale_ts)


if __name__ == "__main__":
    unittest.main()
