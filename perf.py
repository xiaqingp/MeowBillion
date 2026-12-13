"""Lightweight per-request performance observability (metrics only, zero PII)."""

import logging
import re
import threading
import time

logger = logging.getLogger("meowbillion.perf")

_LOCAL = threading.local()
_SAFE_HEADER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def sanitize_trace_header(value):
    text = str(value or "").strip()
    if text and _SAFE_HEADER_RE.fullmatch(text):
        return text
    return "-"


def begin_request(method="", path="", headers=None):
    hdrs = headers or {}
    ctx = {
        "start": time.perf_counter(),
        "method": str(method or "").upper(),
        "path": str(path or ""),
        "db_connection_count": 0,
        "sql_query_count": 0,
        "sql_duration_ms": 0.0,
        "cache_hits": 0,
        "cache_misses": 0,
        "cache_build_ms": 0.0,
        "singleflight_wait_ms": 0.0,
        "gzip_duration_ms": 0.0,
        "response_bytes": 0,
        "load_id": sanitize_trace_header(hdrs.get("X-Dashboard-Load-Id")),
        "req_id": sanitize_trace_header(hdrs.get("X-Request-Id")),
        "attempt": sanitize_trace_header(hdrs.get("X-Request-Attempt")),
    }
    _LOCAL.ctx = ctx
    return ctx


def current_request_metrics():
    return getattr(_LOCAL, "ctx", None)


def record_db_connection():
    ctx = current_request_metrics()
    if ctx is not None:
        ctx["db_connection_count"] += 1


def record_sql(duration_ms):
    ctx = current_request_metrics()
    if ctx is not None:
        ctx["sql_query_count"] += 1
        ctx["sql_duration_ms"] += float(duration_ms)


def record_cache_hit():
    ctx = current_request_metrics()
    if ctx is not None:
        ctx["cache_hits"] += 1


def record_cache_miss(build_ms=0.0):
    ctx = current_request_metrics()
    if ctx is not None:
        ctx["cache_misses"] += 1
        ctx["cache_build_ms"] += float(build_ms)


def record_singleflight_wait(wait_ms):
    ctx = current_request_metrics()
    if ctx is not None:
        ctx["singleflight_wait_ms"] += float(wait_ms)


def record_gzip(duration_ms):
    ctx = current_request_metrics()
    if ctx is not None:
        ctx["gzip_duration_ms"] += float(duration_ms)


def record_response_bytes(size_bytes):
    ctx = current_request_metrics()
    if ctx is not None:
        ctx["response_bytes"] = int(size_bytes)


def emit_request_log(status_code):
    ctx = current_request_metrics()
    if ctx is None:
        return None
    duration_ms = (time.perf_counter() - ctx["start"]) * 1000.0
    snapshot = {
        "method": ctx["method"],
        "path": ctx["path"],
        "status": int(status_code),
        "request_duration_ms": round(duration_ms, 2),
        "db_connection_count": ctx["db_connection_count"],
        "sql_query_count": ctx["sql_query_count"],
        "sql_duration_ms": round(ctx["sql_duration_ms"], 2),
        "cache_hits": ctx["cache_hits"],
        "cache_misses": ctx["cache_misses"],
        "cache_build_ms": round(ctx["cache_build_ms"], 2),
        "singleflight_wait_ms": round(ctx["singleflight_wait_ms"], 2),
        "response_bytes": ctx["response_bytes"],
        "gzip_duration_ms": round(ctx["gzip_duration_ms"], 2),
        "load_id": ctx["load_id"],
        "req_id": ctx["req_id"],
        "attempt": ctx["attempt"],
    }
    if ctx["path"].startswith("/api/"):
        logger.info(
            "[perf] method=%s path=%s status=%d dur_ms=%.2f db_conn=%d sql_n=%d sql_ms=%.2f "
            "cache_hit=%d cache_miss=%d build_ms=%.2f sf_wait_ms=%.2f bytes=%d gzip_ms=%.2f "
            "load_id=%s req_id=%s attempt=%s",
            snapshot["method"],
            snapshot["path"],
            snapshot["status"],
            snapshot["request_duration_ms"],
            snapshot["db_connection_count"],
            snapshot["sql_query_count"],
            snapshot["sql_duration_ms"],
            snapshot["cache_hits"],
            snapshot["cache_misses"],
            snapshot["cache_build_ms"],
            snapshot["singleflight_wait_ms"],
            snapshot["response_bytes"],
            snapshot["gzip_duration_ms"],
            snapshot["load_id"],
            snapshot["req_id"],
            snapshot["attempt"],
        )
    return snapshot


def end_request():
    _LOCAL.ctx = None
