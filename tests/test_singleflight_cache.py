import os
import sqlite3
import tempfile
import threading
import time
import unittest

import cache as app_cache
import database


class SingleFlightAndBoundedCacheTests(unittest.TestCase):
    def setUp(self):
        self.original_db = database.DB_FILE
        self.original_max = app_cache.MAX_CACHE_ENTRIES
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        database.DB_FILE = os.path.join(self.tmpdir.name, "finance.db")
        database.init_db()
        app_cache.clear_all()

    def tearDown(self):
        app_cache.MAX_CACHE_ENTRIES = self.original_max
        app_cache.clear_all()
        database.DB_FILE = self.original_db
        self.tmpdir.cleanup()

    def test_ten_concurrent_requests_coalesce_to_single_computation(self):
        started = threading.Event()
        release = threading.Event()
        calls = 0
        calls_lock = threading.Lock()

        def slow_builder():
            nonlocal calls
            with calls_lock:
                calls += 1
            started.set()
            release.wait(timeout=3.0)
            return {"net_worth": 12345.67}

        results = []
        errors = []

        def worker():
            try:
                results.append(app_cache.get_or_set("user-1", "allocation_accounts", slow_builder))
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        self.assertTrue(started.wait(timeout=2.0))
        time.sleep(0.05)  # allow all waiters to enter single-flight wait
        release.set()
        for t in threads:
            t.join(timeout=3.0)

        self.assertEqual(errors, [])
        self.assertEqual(calls, 1)
        self.assertEqual(len(results), 10)
        self.assertTrue(all(r == {"net_worth": 12345.67} for r in results))
        self.assertEqual(app_cache.get_cache_stats()["inflight"], 0)

    def test_different_users_and_namespaces_do_not_block_each_other(self):
        u1_started = threading.Event()
        u1_release = threading.Event()
        u2_done = threading.Event()
        ns2_done = threading.Event()

        def slow_u1():
            u1_started.set()
            u1_release.wait(timeout=3.0)
            return {"who": "u1-ns1"}

        t1 = threading.Thread(target=lambda: app_cache.get_or_set("u1", "ns1", slow_u1))
        t1.start()
        self.assertTrue(u1_started.wait(timeout=2.0))

        # Different user same namespace must complete immediately while u1 is blocked.
        def run_u2():
            val = app_cache.get_or_set("u2", "ns1", lambda: {"who": "u2-ns1"})
            self.assertEqual(val, {"who": "u2-ns1"})
            u2_done.set()

        # Same user different namespace must also complete immediately.
        def run_ns2():
            val = app_cache.get_or_set("u1", "ns2", lambda: {"who": "u1-ns2"})
            self.assertEqual(val, {"who": "u1-ns2"})
            ns2_done.set()

        t2 = threading.Thread(target=run_u2)
        t3 = threading.Thread(target=run_ns2)
        t2.start()
        t3.start()
        self.assertTrue(u2_done.wait(timeout=1.5), "Different user was blocked by u1")
        self.assertTrue(ns2_done.wait(timeout=1.5), "Different namespace was blocked by ns1")

        u1_release.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        t3.join(timeout=2.0)

    def test_exception_releases_all_waiters_and_cleans_up_inflight(self):
        started = threading.Event()
        release = threading.Event()

        def failing_builder():
            started.set()
            release.wait(timeout=3.0)
            raise RuntimeError("boom-db-error")

        errors = []

        def worker():
            try:
                app_cache.get_or_set("u1", "failing_ns", failing_builder)
            except RuntimeError as exc:
                errors.append(str(exc))

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        self.assertTrue(started.wait(timeout=2.0))
        time.sleep(0.05)
        release.set()
        for t in threads:
            t.join(timeout=3.0)

        self.assertEqual(errors, ["boom-db-error"] * 5)
        self.assertEqual(app_cache.get_cache_stats()["inflight"], 0)
        # Subsequent call recovers cleanly.
        self.assertEqual(app_cache.get_or_set("u1", "failing_ns", lambda: {"ok": True}), {"ok": True})

    def test_waiter_timeout_does_not_hang_indefinitely(self):
        started = threading.Event()
        release = threading.Event()

        def stuck_leader():
            started.set()
            release.wait(timeout=3.0)
            return {"from": "leader"}

        leader = threading.Thread(target=lambda: app_cache.get_or_set("u1", "slow_ns", stuck_leader))
        leader.start()
        self.assertTrue(started.wait(timeout=2.0))

        t0 = time.perf_counter()
        waiter_result = app_cache.get_or_set(
            "u1",
            "slow_ns",
            lambda: {"from": "waiter-fallback"},
            wait_timeout=0.05,
        )
        elapsed = time.perf_counter() - t0
        self.assertEqual(waiter_result, {"from": "waiter-fallback"})
        self.assertLess(elapsed, 1.0)

        release.set()
        leader.join(timeout=2.0)
        self.assertEqual(app_cache.get_cache_stats()["inflight"], 0)

    def test_nested_and_reentrant_cache_calls_do_not_deadlock(self):
        # Pattern mirroring allocation_history -> allocation_accounts
        def outer_builder():
            inner = app_cache.get_or_set("u1", "allocation_accounts", lambda: {"net_worth": 500})
            return {"history": [inner["net_worth"]]}

        res = app_cache.get_or_set("u1", "allocation_history", outer_builder)
        self.assertEqual(res, {"history": [500]})

        # Direct same-key re-entrancy must also never deadlock.
        depth = 0

        def reentrant_builder():
            nonlocal depth
            depth += 1
            if depth == 1:
                return app_cache.get_or_set("u1", "reentrant_key", reentrant_builder)
            return {"depth": depth}

        self.assertEqual(app_cache.get_or_set("u1", "reentrant_key", reentrant_builder), {"depth": 2})
        self.assertEqual(app_cache.get_cache_stats()["inflight"], 0)

    def test_waiter_does_not_reuse_stale_result_when_db_changes_mid_flight(self):
        started = threading.Event()
        allow_finish = threading.Event()
        build_calls = []

        def builder():
            call_num = len(build_calls) + 1
            build_calls.append(call_num)
            if call_num == 1:
                started.set()
                allow_finish.wait(timeout=3.0)
                return {"version": "stale-1"}
            return {"version": "fresh-2"}

        leader_out = []
        waiter_out = []

        leader = threading.Thread(target=lambda: leader_out.append(app_cache.get_or_set("u1", "race_ns", builder)))
        leader.start()
        self.assertTrue(started.wait(timeout=2.0))

        waiter = threading.Thread(target=lambda: waiter_out.append(app_cache.get_or_set("u1", "race_ns", builder)))
        waiter.start()
        time.sleep(0.05)

        # External financial DB mutation occurs while leader is mid-flight (triggers ledger_version++).
        conn = sqlite3.connect(database.DB_FILE)
        try:
            conn.execute(
                """
                INSERT INTO transactions (transaction_id, user_id, date, merchant, amount, direction, type, ipay)
                VALUES ('tx-sf-race', 'u1', '2026-12-01', 'Race', 10.0, 'outflow', 'Food', -10.0)
                """
            )
            conn.commit()
        finally:
            conn.close()

        allow_finish.set()
        leader.join(timeout=3.0)
        waiter.join(timeout=3.0)

        self.assertEqual(leader_out, [{"version": "stale-1"}])
        # Waiter MUST NOT reuse stale-1; it retries and gets fresh-2!
        self.assertEqual(waiter_out, [{"version": "fresh-2"}])
        self.assertEqual(len(build_calls), 2)
        self.assertEqual(app_cache.get("u1", "race_ns"), {"version": "fresh-2"})

    def test_bounded_lru_cache_evicts_least_recently_used_entries(self):
        app_cache.MAX_CACHE_ENTRIES = 3
        app_cache.get_or_set("u1", "k1", lambda: 1)
        app_cache.get_or_set("u1", "k2", lambda: 2)
        app_cache.get_or_set("u1", "k3", lambda: 3)
        # Touch k1 so k2 becomes least recently used.
        self.assertEqual(app_cache.get("u1", "k1"), 1)
        # Adding k4 must evict k2 and keep total entries bounded at 3.
        app_cache.get_or_set("u1", "k4", lambda: 4)

        self.assertEqual(app_cache.get_cache_stats()["entries"], 3)
        self.assertIs(app_cache.get("u1", "k2"), app_cache._MISSING)
        self.assertEqual(app_cache.get("u1", "k1"), 1)
        self.assertEqual(app_cache.get("u1", "k3"), 3)
        self.assertEqual(app_cache.get("u1", "k4"), 4)

    def test_late_finishing_older_version_cannot_overwrite_newer_cached_version(self):
        old_started = threading.Event()
        old_release = threading.Event()

        def slow_old(snap_conn):
            old_started.set()
            old_release.wait(timeout=3.0)
            return {"snapshot": "v0"}

        t_old = threading.Thread(
            target=lambda: app_cache.get_or_set("u1", "mono_ns", slow_old, deps=("ledger",), pass_conn=True)
        )
        t_old.start()
        self.assertTrue(old_started.wait(timeout=2.0))

        # Bump u1 ledger_version to 1 and populate cache for v1 while v0 is still running.
        conn = sqlite3.connect(database.DB_FILE)
        try:
            conn.execute(
                """
                INSERT INTO transactions (transaction_id, user_id, date, merchant, amount, direction, type, ipay)
                VALUES ('tx-mono', 'u1', '2026-12-01', 'Newer', 25.0, 'outflow', 'Food', -25.0)
                """
            )
            conn.commit()
        finally:
            conn.close()

        newer = app_cache.get_or_set("u1", "mono_ns", lambda _c: {"snapshot": "v1"}, deps=("ledger",), pass_conn=True)
        self.assertEqual(newer, {"snapshot": "v1"})

        # Now let the slower v0 computation finish; it MUST NOT overwrite v1 in cache!
        old_release.set()
        t_old.join(timeout=3.0)
        self.assertEqual(app_cache.get("u1", "mono_ns", deps=("ledger",)), {"snapshot": "v1"})


if __name__ == "__main__":
    unittest.main()
