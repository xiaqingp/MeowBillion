import gzip
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from flask import Flask, g, request, jsonify, send_from_directory
from dotenv import load_dotenv

import cache as app_cache
import perf
from database import checkpoint_wal, close_request_db, init_db
from routes_plaid import plaid_bp
from routes_transactions import transactions_bp
from routes_config import config_bp
from routes_metadata import metadata_bp
from auth import auth_bp

load_dotenv()

app = Flask(__name__, static_folder='.', static_url_path='')
app.secret_key = os.getenv("APP_SECRET_KEY", "dev-local-change-me")

# Register Blueprints
app.register_blueprint(auth_bp)
app.register_blueprint(plaid_bp)
app.register_blueprint(transactions_bp)
app.register_blueprint(config_bp)
app.register_blueprint(metadata_bp)

DAILY_SYNC_TIME_KEY = "daily_sync_time"
DAILY_AUTO_SYNC_DATE_KEY = "daily_auto_sync_date"
DEFAULT_DAILY_SYNC_TIME = "16:00"


@app.before_request
def require_login_for_api():
    perf.begin_request(method=request.method, path=request.path, headers=request.headers)
    public_auth_paths = {
        "/api/auth/status",
        "/api/auth/setup",
        "/api/auth/signup",
        "/api/auth/login",
        "/api/auth/mobile/login",
    }
    if not request.path.startswith("/api/") or request.path in public_auth_paths:
        return None
    from auth import authenticate_mobile_token, current_user_id
    if current_user_id():
        return None
    mobile_session = authenticate_mobile_token(request.headers.get("Authorization"))
    if mobile_session:
        g.mobile_user_id = mobile_session["user_id"]
        g.mobile_session_id = mobile_session["session_id"]
        return None
    if not current_user_id():
        return jsonify({"error": "Authentication required"}), 401
    return None

COMPRESSIBLE_MIMETYPES = frozenset({
    "application/json",
    "text/html",
    "text/css",
    "application/javascript",
    "text/javascript",
    "image/svg+xml",
})
GZIP_MIN_BYTES = 512
STATIC_CACHE_EXTENSIONS = (".js", ".css", ".svg", ".png", ".ico", ".woff2")


NON_DATA_MUTATION_PATHS = frozenset({
    "/api/auth/login",
    "/api/auth/mobile/login",
    "/api/auth/logout",
    "/api/auth/mobile/logout",
    "/api/create_link_token",
})


@app.after_request
def optimize_http_response(response):
    path = request.path or ""
    if (
        path.startswith("/api/")
        and request.method in ("POST", "PUT", "PATCH", "DELETE")
        and 200 <= response.status_code < 300
        and path not in NON_DATA_MUTATION_PATHS
    ):
        from auth import current_user_id
        user_id = current_user_id()
        if user_id:
            app_cache.invalidate_user(user_id)
    if not path.startswith("/api/"):
        if path in ("/", "/index.html"):
            response.headers["Cache-Control"] = "no-cache"
        elif path.endswith(STATIC_CACHE_EXTENSIONS):
            if request.args.get("v") or path.startswith("/vendor/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "public, max-age=300"

    if (
        200 <= response.status_code < 300
        and "Content-Encoding" not in response.headers
        and "gzip" in request.headers.get("Accept-Encoding", "").lower()
        and response.mimetype in COMPRESSIBLE_MIMETYPES
    ):
        response.direct_passthrough = False
        body = response.get_data()
        if len(body) >= GZIP_MIN_BYTES:
            t_gz = time.perf_counter()
            compressed = gzip.compress(body, compresslevel=6)
            perf.record_gzip((time.perf_counter() - t_gz) * 1000.0)
            if len(compressed) < len(body):
                response.close()
                response.set_data(compressed)
                response.headers["Content-Encoding"] = "gzip"
                response.headers["Content-Length"] = str(len(compressed))
                response.vary.add("Accept-Encoding")
    content_length = response.calculate_content_length()
    if content_length is not None:
        perf.record_response_bytes(content_length)
    perf.emit_request_log(response.status_code)
    return response


@app.teardown_request
def cleanup_perf_context(_exc=None):
    perf.end_request()


@app.teardown_appcontext
def cleanup_request_db(exc=None):
    close_request_db(exc)


@app.route('/')
def index():
    return send_from_directory('.', 'index.html')

@app.route('/api/credentials_status')
def credentials_status():
    last_sync = "N/A"
    last_attempt = "N/A"
    try:
        from database import get_db
        from auth import current_user_id
        from routes_plaid import load_user_plaid_credentials
        user_id = current_user_id()
        creds = load_user_plaid_credentials(user_id)
        conn = get_db()
        cursor = conn.cursor()
        for key, target in ((f"{user_id}:last_success_at", "success"), (f"{user_id}:last_sync_attempt_at", "attempt"), (f"{user_id}:last_sync_time", "legacy")):
            cursor.execute("SELECT value FROM sync_metadata WHERE key = ?", (key,))
            row = cursor.fetchone()
            if row and target == "success":
                last_sync = row[0]
            elif row and target == "attempt":
                last_attempt = row[0]
            elif row and target == "legacy" and last_sync == "N/A":
                last_sync = row[0]
        conn.close()
    except Exception as e:
        print(f"Error querying last_sync_time: {e}")
        creds = None
        
    return jsonify({
        "has_credentials": bool(creds),
        "env": (creds or {}).get("environment", "development"),
        "last_sync_time": last_sync,
        "last_success_at": last_sync,
        "last_sync_attempt_at": last_attempt
    })


def normalize_daily_sync_time(value):
    value = str(value or "").strip()
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("Daily sync time must use 24-hour HH:MM format")
    return value


def load_daily_sync_time(conn):
    row = conn.execute("SELECT value FROM app_config WHERE key = ?", (DAILY_SYNC_TIME_KEY,)).fetchone()
    try:
        return normalize_daily_sync_time(row["value"] if row else DEFAULT_DAILY_SYNC_TIME)
    except ValueError:
        return DEFAULT_DAILY_SYNC_TIME


def current_user_is_admin(conn, user_id):
    row = conn.execute("SELECT role FROM users WHERE id = ? AND active = 1", (user_id,)).fetchone()
    return bool(row and row["role"] == "admin")


@app.route('/api/sync_schedule', methods=['GET', 'POST'])
def sync_schedule_api():
    from auth import current_user_id
    from database import get_db

    user_id = current_user_id()
    with get_db() as conn:
        can_edit = current_user_is_admin(conn, user_id)
        if request.method == 'POST':
            if not can_edit:
                return jsonify({"error": "Only an administrator can change the daily sync time"}), 403
            try:
                daily_sync_time = normalize_daily_sync_time((request.get_json(silent=True) or {}).get("daily_sync_time"))
            except ValueError as error:
                return jsonify({"error": str(error)}), 400
            conn.execute(
                """
                INSERT INTO app_config (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
                """,
                (DAILY_SYNC_TIME_KEY, daily_sync_time),
            )
            conn.commit()
        return jsonify({"daily_sync_time": load_daily_sync_time(conn), "can_edit": can_edit})

def warm_overview_caches(user_ids=None):
    from database import get_db
    from routes_plaid import build_allocation_accounts_payload, build_allocation_history_payload
    from routes_transactions import build_monthly_analysis_payload, build_reimbursement_summary_payload

    if user_ids is None:
        conn = get_db()
        try:
            user_ids = [r["id"] for r in conn.execute("SELECT id FROM users WHERE active = 1").fetchall()]
        finally:
            conn.close()

    for user_id in user_ids:
        try:
            # Warm monthly_analysis first so any one-time default config seeding happens
            # before the remaining caches record their steady-state DB file fingerprint.
            build_monthly_analysis_payload(user_id=user_id)
            build_allocation_accounts_payload(user_id=user_id)
            build_allocation_history_payload(user_id=user_id)
            build_reimbursement_summary_payload(user_id=user_id)
        except Exception as warm_err:
            print(f" * Overview cache warmup skipped for user {user_id}: {warm_err}")


_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_STARTED = False


def start_scheduler():
    global _SCHEDULER_STARTED
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return False
        _SCHEDULER_STARTED = True

    from datetime import datetime
    
    def scheduler_loop():
        print(" * Background Auto-Sync Scheduler started.", flush=True)
        warm_overview_caches()
        print(" * Overview cache warmup complete.", flush=True)
        while True:
            try:
                from database import get_db
                from routes_plaid import perform_sync
                conn = get_db()
                try:
                    now = datetime.now()
                    sync_time = load_daily_sync_time(conn)
                    scheduled_at = datetime.fromisoformat(f"{now.date().isoformat()}T{sync_time}")
                    last_run = conn.execute(
                        "SELECT value FROM sync_metadata WHERE key = ?", (DAILY_AUTO_SYNC_DATE_KEY,)
                    ).fetchone()
                    should_run = now >= scheduled_at and not (last_run and last_run["value"] == now.date().isoformat())
                    users = [r["id"] for r in conn.execute("SELECT id FROM users WHERE active = 1").fetchall()] if should_run else []
                finally:
                    conn.close()
                if not should_run:
                    time.sleep(30)
                    continue
                print(f" * [{datetime.now().isoformat()}] Starting scheduled auto-sync ({sync_time})...", flush=True)
                total_new = 0
                for user_id in users:
                    try:
                        total_new += int((perform_sync(user_id=user_id) or {}).get("new_transactions_count") or 0)
                    except Exception as user_err:
                        print(f" * [{datetime.now().isoformat()}] Auto-sync failed for user {user_id}: {user_err}", flush=True)
                conn = get_db()
                try:
                    conn.execute(
                        "INSERT OR REPLACE INTO sync_metadata (key, value) VALUES (?, ?)",
                        (DAILY_AUTO_SYNC_DATE_KEY, datetime.now().date().isoformat()),
                    )
                    conn.commit()
                finally:
                    conn.close()
                checkpoint_wal()
                warm_overview_caches(users)
                print(f" * [{datetime.now().isoformat()}] Auto-sync complete. Synced {total_new} transactions.", flush=True)
            except Exception as e:
                print(f" * [{datetime.now().isoformat()}] Auto-sync failed: {e}", flush=True)
            time.sleep(30)
                
    t = threading.Thread(target=scheduler_loop, daemon=True)
    t.start()
    return True


def configure_perf_logging():
    if not perf.logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(message)s"))
        perf.logger.addHandler(handler)
        perf.logger.setLevel(logging.INFO)
        perf.logger.propagate = False


def resolve_server_bind():
    port = os.environ.get('PORT')
    if not port:
        import socket
        test_port = 8090
        while True:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s.bind(('127.0.0.1', test_port))
                    port = test_port
                    break
                except OSError:
                    test_port += 1
        os.environ['PORT'] = str(port)
    else:
        port = int(port)

    host = os.environ.get('HOST', '127.0.0.1')
    try:
        threads = max(2, int(os.environ.get('WAITRESS_THREADS', '8')))
    except ValueError:
        threads = 8
    return host, port, threads


def run_server():
    configure_perf_logging()
    # Initialize DB (and auto-migrate columns if necessary)
    init_db()
    # Start auto-sync scheduler (and background Overview cache warmup)
    start_scheduler()

    host, port, threads = resolve_server_bind()
    display_host = '127.0.0.1' if host in ('0.0.0.0', '') else host
    print(f" * MeowBillion listening on: http://{display_host}:{port}", flush=True)
    if host == '0.0.0.0':
        print(f" * Tailscale/LAN access: http://<your-tailscale-ip>:{port}", flush=True)

    debug_mode = os.environ.get('FLASK_DEBUG', '').strip().lower() in ('1', 'true', 'yes')
    if debug_mode:
        app.run(host=host, port=port, debug=True, use_reloader=False, threaded=True)
    else:
        from waitress import serve
        print(f" * Serving with Waitress (threads={threads}, HTTP/1.1 Keep-Alive enabled)", flush=True)
        serve(app, host=host, port=port, threads=threads)


if __name__ == '__main__':
    run_server()
