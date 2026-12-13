import http.client
import os
import tempfile
import threading
import unittest
from unittest.mock import patch

from waitress.server import create_server

import database
import server


class WaitressServerTests(unittest.TestCase):
    def setUp(self):
        self.original_db = database.DB_FILE
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        database.DB_FILE = os.path.join(self.tmpdir.name, "finance.db")
        database.init_db()

    def tearDown(self):
        database.DB_FILE = self.original_db
        self.tmpdir.cleanup()

    def test_start_scheduler_is_idempotent(self):
        original_started = server._SCHEDULER_STARTED
        server._SCHEDULER_STARTED = False
        created = []

        class DummyThread:
            def __init__(self, target=None, daemon=None):
                created.append((target, daemon))

            def start(self):
                pass

        try:
            with patch.object(server.threading, "Thread", DummyThread):
                self.assertTrue(server.start_scheduler())
                self.assertFalse(server.start_scheduler())
            self.assertEqual(len(created), 1)
        finally:
            server._SCHEDULER_STARTED = original_started

    def test_run_server_initializes_db_scheduler_and_invokes_waitress(self):
        calls = []
        with patch.object(server, "init_db", side_effect=lambda: calls.append("init_db")), \
             patch.object(server, "start_scheduler", side_effect=lambda: calls.append("start_scheduler")), \
             patch.dict(os.environ, {"HOST": "127.0.0.1", "PORT": "8099", "FLASK_DEBUG": "", "WAITRESS_THREADS": "6"}), \
             patch("waitress.serve", side_effect=lambda app, host, port, threads: calls.append(("serve", host, port, threads))):
            server.run_server()

        self.assertEqual(calls, ["init_db", "start_scheduler", ("serve", "127.0.0.1", 8099, 6)])

    def test_waitress_reuses_single_tcp_connection_with_http11_keep_alive(self):
        wsgi_server = create_server(server.app, host="127.0.0.1", port=0, threads=2)
        port = wsgi_server.effective_port
        thread = threading.Thread(target=wsgi_server.run, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/api/auth/status", headers={"Connection": "keep-alive"})
                res1 = conn.getresponse()
                body1 = res1.read()
                local_addr_1 = conn.sock.getsockname()
                self.assertEqual(res1.status, 200)
                self.assertIn(b"authenticated", body1)
                self.assertNotEqual((res1.getheader("Connection") or "").lower(), "close")

                conn.request("GET", "/api/auth/status", headers={"Connection": "keep-alive"})
                res2 = conn.getresponse()
                body2 = res2.read()
                local_addr_2 = conn.sock.getsockname()
                self.assertEqual(res2.status, 200)
                self.assertIn(b"authenticated", body2)
                # Same client ephemeral port proves the exact TCP connection was reused.
                self.assertEqual(local_addr_1, local_addr_2)
            finally:
                conn.close()
        finally:
            wsgi_server.close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
