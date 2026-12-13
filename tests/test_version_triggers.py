import os
import sqlite3
import tempfile
import unittest

import auth
import database


class VersionTriggerTests(unittest.TestCase):
    def setUp(self):
        self.original_db = database.DB_FILE
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        database.DB_FILE = os.path.join(self.tmpdir.name, "finance.db")
        database.init_db()
        conn = database.get_db()
        try:
            self.user_a = auth.create_user(conn, "a@example.com", "password123", "User A", "admin")
            self.user_b = auth.create_user(conn, "b@example.com", "password123", "User B", "user")
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        database.DB_FILE = self.original_db
        self.tmpdir.cleanup()

    def _versions(self, user_id):
        conn = database.get_db()
        try:
            return database.get_data_versions(conn, user_id)
        finally:
            conn.close()

    def test_transactions_bump_only_acting_user_ledger_version(self):
        a0 = self._versions(self.user_a)
        b0 = self._versions(self.user_b)

        conn = database.get_db()
        try:
            conn.execute(
                """
                INSERT INTO transactions (transaction_id, user_id, date, merchant, amount, direction, type, ipay)
                VALUES ('tx-1', ?, '2026-12-01', 'Cafe', 10.0, 'outflow', 'Food', -10.0)
                """,
                (self.user_a,),
            )
            conn.commit()
        finally:
            conn.close()

        a1 = self._versions(self.user_a)
        self.assertEqual(a1[0], a0[0] + 1)  # ledger_version bumped
        self.assertEqual(a1[1], a0[1])      # portfolio_version unchanged
        self.assertEqual(a1[2], a0[2])      # config_version unchanged
        self.assertEqual(self._versions(self.user_b), b0)  # user B untouched

        # UPDATE and DELETE also bump ledger_version
        conn = database.get_db()
        try:
            conn.execute("UPDATE transactions SET type = 'Dining' WHERE transaction_id = 'tx-1'")
            conn.commit()
            a2 = database.get_data_versions(conn, self.user_a)
            self.assertEqual(a2[0], a1[0] + 1)

            conn.execute("DELETE FROM transactions WHERE transaction_id = 'tx-1'")
            conn.commit()
            a3 = database.get_data_versions(conn, self.user_a)
            self.assertEqual(a3[0], a2[0] + 1)
        finally:
            conn.close()

    def test_all_portfolio_tables_bump_portfolio_version_including_replace(self):
        conn = database.get_db()
        try:
            v = database.get_data_versions(conn, self.user_a)
            operations = [
                (
                    "INSERT OR REPLACE INTO accounts (account_id, user_id, name, type, balance_current) VALUES ('acc-1', ?, 'Chk', 'depository', 100.0)",
                    (self.user_a,),
                ),
                (
                    "INSERT OR REPLACE INTO account_balances_history (date, account_id, user_id, balance_current) VALUES ('2026-12-01', 'acc-1', ?, 100.0)",
                    (self.user_a,),
                ),
                (
                    "INSERT INTO account_allocation_snapshots (account_id, user_id, date, cash_pct, stock_pct, bond_pct, real_estate_pct) VALUES ('acc-1', ?, '2026-12-01', 100, 0, 0, 0)",
                    (self.user_a,),
                ),
                (
                    "INSERT OR REPLACE INTO allocation_history_snapshots (user_id, date, cash, stock, bond, real_estate, liabilities, net_worth, source) VALUES (?, '2026-12-01', 100, 0, 0, 0, 0, 100, 'daily_sync')",
                    (self.user_a,),
                ),
                (
                    "INSERT INTO account_value_estimates (user_id, account_id, date, value, cash_pct, stock_pct, bond_pct, real_estate_pct) VALUES (?, 'acc-1', '2026-12-01', 100, 100, 0, 0, 0)",
                    (self.user_a,),
                ),
                (
                    "INSERT INTO manual_assets (asset_id, user_id, name, value) VALUES ('m-1', ?, 'Home', 500000)",
                    (self.user_a,),
                ),
                (
                    "INSERT INTO manual_asset_values (user_id, asset_id, date, value) VALUES (?, 'm-1', '2026-12-01', 500000)",
                    (self.user_a,),
                ),
                (
                    "INSERT OR REPLACE INTO allocation_overrides (account_id, user_id, cash_pct, stock_pct, bond_pct, real_estate_pct) VALUES ('acc-1', ?, 100, 0, 0, 0)",
                    (self.user_a,),
                ),
            ]
            for sql, params in operations:
                conn.execute(sql, params)
                conn.commit()
                nv = database.get_data_versions(conn, self.user_a)
                self.assertEqual(nv[0], v[0], f"ledger should not change for {sql}")
                self.assertGreater(nv[1], v[1], f"portfolio must bump for {sql}")
                self.assertEqual(nv[2], v[2], f"config should not change for {sql}")
                v = nv
        finally:
            conn.close()

    def test_ownership_change_bumps_both_old_and_new_users(self):
        conn = database.get_db()
        try:
            conn.execute(
                "INSERT INTO manual_assets (asset_id, user_id, name, value) VALUES ('m-own', ?, 'Asset', 100)",
                (self.user_a,),
            )
            conn.commit()
            va0 = database.get_data_versions(conn, self.user_a)
            vb0 = database.get_data_versions(conn, self.user_b)

            conn.execute("UPDATE manual_assets SET user_id = ? WHERE asset_id = 'm-own'", (self.user_b,))
            conn.commit()
            va1 = database.get_data_versions(conn, self.user_a)
            vb1 = database.get_data_versions(conn, self.user_b)

            self.assertEqual(va1[1], va0[1] + 1)
            self.assertEqual(vb1[1], vb0[1] + 1)
        finally:
            conn.close()

    def test_app_config_bumps_global_config_version(self):
        v0 = self._versions(self.user_a)
        conn = database.get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO app_config (key, value) VALUES (?, ?)",
                (f"{self.user_a}:categories_config", "{}"),
            )
            conn.commit()
            v1 = database.get_data_versions(conn, self.user_a)
            self.assertEqual(v1[2], v0[2] + 1)
            self.assertEqual(v1[0], v0[0])
            self.assertEqual(v1[1], v0[1])
        finally:
            conn.close()

    def test_non_financial_tables_do_not_bump_any_financial_version(self):
        v0 = self._versions(self.user_a)
        conn = database.get_db()
        try:
            conn.execute(
                """
                INSERT INTO mobile_session_tokens
                    (id, user_id, token_hash, device_name, created_at, expires_at, last_used_at)
                VALUES ('s1', ?, 'hash1', 'Phone', '2026-12-01', '2027-01-01', '2026-12-01')
                """,
                (self.user_a,),
            )
            conn.execute("UPDATE mobile_session_tokens SET last_used_at = '2026-12-13' WHERE id = 's1'")
            conn.execute(
                "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES (?, ?)",
                (f"{self.user_a}:last_sync_time", "2026-12-13 09:00:00"),
            )
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(self._versions(self.user_a), v0)

    def test_rolled_back_transaction_does_not_bump_version(self):
        v0 = self._versions(self.user_a)
        conn = sqlite3.connect(database.DB_FILE)
        try:
            conn.execute(
                """
                INSERT INTO transactions (transaction_id, user_id, date, merchant, amount, direction, type, ipay)
                VALUES ('tx-rb', ?, '2026-12-01', 'Ghost', 99.0, 'outflow', 'Food', -99.0)
                """,
                (self.user_a,),
            )
            conn.rollback()
        finally:
            conn.close()

        self.assertEqual(self._versions(self.user_a), v0)


if __name__ == "__main__":
    unittest.main()
