"""Thread-safe bounded in-process cache with Single-Flight and SQLite WAL snapshot versioning.

Consistency guarantees:
1. Version numbers (user ledger/portfolio + global config) are maintained by SQLite triggers
   inside the same atomic transaction as every financial table write (including external writes
   and rollbacks).
2. Every cache read and build pins a SQLite WAL read snapshot (`database.read_snapshot`),
   reading the version tuple and all business queries on the same connection & snapshot.
3. Cache entries are bound to `(db_identity, user_id, namespace) -> (version_tuple, value)`,
   where `db_identity` checks only `(DB_FILE, st_ino)` so backup restores / DB swaps auto-invalidate
   while normal writes, WAL checkpoints, and `last_used_at` heartbeats NEVER cause false misses.
4. Late-finishing older computations can never overwrite a newer cached version, and
   superseded in-flight builds are marked stale so waiters retry on the latest version.
"""

from collections import OrderedDict
import os
import threading
import time

import database
import perf

_MISSING = object()
_LOCK = threading.RLock()
_STORE = OrderedDict()  # (db_id, user_id, namespace) -> (version_tuple, value)
_INFLIGHT = {}  # (db_id, user_id, namespace, version_tuple) -> _InFlightCall
_USER_GENERATIONS = {}  # user_id -> int
_GLOBAL_GENERATION = 0
_THREAD_LOCAL = threading.local()

DEFAULT_DEPS = ("ledger", "portfolio", "config")
_DEP_INDEX = {"ledger": 0, "portfolio": 1, "config": 2}

MAX_CACHE_ENTRIES = 128
SINGLEFLIGHT_WAIT_TIMEOUT_SECONDS = 30.0


class _InFlightCall:
    __slots__ = (
        "event",
        "version",
        "user_gen",
        "global_gen",
        "value",
        "error",
        "stale",
    )

    def __init__(self, version, user_gen, global_gen):
        self.event = threading.Event()
        self.version = version
        self.user_gen = user_gen
        self.global_gen = global_gen
        self.value = _MISSING
        self.error = None
        self.stale = False


def _active_keys():
    active = getattr(_THREAD_LOCAL, "active_keys", None)
    if active is None:
        active = set()
        _THREAD_LOCAL.active_keys = active
    return active


def _get_db_identity():
    """Return `(DB_FILE, st_ino)`. Stable across writes & WAL checkpoints; changes on DB file replacement."""
    db_path = database.DB_FILE
    try:
        st = os.stat(db_path)
        return (db_path, st.st_ino)
    except OSError:
        return (db_path, None)


def _normalize_deps(deps):
    if not deps:
        return DEFAULT_DEPS
    return tuple(d for d in ("ledger", "portfolio", "config") if d in deps)


def _read_version_tuple(conn, user_id, deps):
    full_versions = database.get_data_versions(conn, user_id)
    return tuple(full_versions[_DEP_INDEX[d]] for d in deps)


def _store_put_locked(store_key, version, value):
    existing = _STORE.get(store_key)
    if existing is not None and existing[0] > version:
        # Never downgrade a newer cached version with a late-finishing older snapshot.
        return False
    _STORE[store_key] = (version, value)
    _STORE.move_to_end(store_key)
    max_entries = max(1, int(MAX_CACHE_ENTRIES))
    while len(_STORE) > max_entries:
        _STORE.popitem(last=False)
    return True


def _invoke_builder(builder, snap_conn, pass_conn):
    if pass_conn:
        return builder(snap_conn)
    return builder()


def get(user_id, namespace, deps=DEFAULT_DEPS, conn=None):
    if not user_id:
        return _MISSING
    norm_deps = _normalize_deps(deps)
    db_id = _get_db_identity()
    with database.read_snapshot(conn) as snap_conn:
        version = _read_version_tuple(snap_conn, user_id, norm_deps)
    store_key = (db_id, user_id, namespace)
    with _LOCK:
        entry = _STORE.get(store_key)
        if entry is None:
            return _MISSING
        cached_version, value = entry
        if cached_version != version:
            if cached_version < version:
                _STORE.pop(store_key, None)
            return _MISSING
        _STORE.move_to_end(store_key)
        perf.record_cache_hit()
        return value


def get_or_set(
    user_id,
    namespace,
    builder,
    use_cache=True,
    wait_timeout=None,
    deps=DEFAULT_DEPS,
    conn=None,
    pass_conn=False,
):
    if not use_cache or not user_id:
        with database.read_snapshot(conn) as snap_conn:
            t0 = time.perf_counter()
            value = _invoke_builder(builder, snap_conn, pass_conn)
            perf.record_cache_miss((time.perf_counter() - t0) * 1000.0)
            return value

    norm_deps = _normalize_deps(deps)
    active = _active_keys()
    active_key = (user_id, namespace)
    if active_key in active:
        with database.read_snapshot(conn) as snap_conn:
            t0 = time.perf_counter()
            value = _invoke_builder(builder, snap_conn, pass_conn)
            perf.record_cache_miss((time.perf_counter() - t0) * 1000.0)
            return value

    timeout = SINGLEFLIGHT_WAIT_TIMEOUT_SECONDS if wait_timeout is None else float(wait_timeout)

    for attempt in range(2):
        db_id = _get_db_identity()
        is_leader = False
        flight = None
        version = None
        store_key = (db_id, user_id, namespace)
        flight_key = None

        # Open a WAL read snapshot; if we become leader we compute INSIDE this exact snapshot.
        # If we hit cache or become a waiter, we exit the snapshot immediately before waiting.
        with database.read_snapshot(conn) as snap_conn:
            version = _read_version_tuple(snap_conn, user_id, norm_deps)
            flight_key = (db_id, user_id, namespace, version)
            with _LOCK:
                entry = _STORE.get(store_key)
                if entry is not None and entry[0] == version:
                    _STORE.move_to_end(store_key)
                    perf.record_cache_hit()
                    return entry[1]
                if entry is not None and entry[0] < version:
                    _STORE.pop(store_key, None)

                flight = _INFLIGHT.get(flight_key)
                if flight is None:
                    user_gen = _USER_GENERATIONS.get(user_id, 0)
                    global_gen = _GLOBAL_GENERATION
                    flight = _InFlightCall(version, user_gen, global_gen)
                    _INFLIGHT[flight_key] = flight
                    is_leader = True

            if is_leader:
                active.add(active_key)
                try:
                    t0 = time.perf_counter()
                    value = _invoke_builder(builder, snap_conn, pass_conn)
                    build_ms = (time.perf_counter() - t0) * 1000.0
                    perf.record_cache_miss(build_ms)
                except BaseException as exc:
                    flight.error = exc
                    with _LOCK:
                        if _INFLIGHT.get(flight_key) is flight:
                            _INFLIGHT.pop(flight_key, None)
                    flight.event.set()
                    raise
                finally:
                    active.discard(active_key)

        if is_leader:
            # Verify whether the database version advanced while we built.
            # Running this after closing snap_conn checks the latest committed WAL version.
            latest_db_id = _get_db_identity()
            if latest_db_id == db_id:
                with database.read_snapshot(conn) as check_conn:
                    version_after = _read_version_tuple(check_conn, user_id, norm_deps)
            else:
                version_after = None

            try:
                with _LOCK:
                    is_fresh = (
                        latest_db_id == db_id
                        and version_after == version
                        and _USER_GENERATIONS.get(user_id, 0) == flight.user_gen
                        and _GLOBAL_GENERATION == flight.global_gen
                    )
                    flight.value = value
                    flight.stale = not is_fresh
                    if is_fresh:
                        _store_put_locked(store_key, version, value)
                return value
            finally:
                with _LOCK:
                    if _INFLIGHT.get(flight_key) is flight:
                        _INFLIGHT.pop(flight_key, None)
                flight.event.set()

        # Waiter path (outside read_snapshot so we never hold a WAL read lock while sleeping)
        t_wait = time.perf_counter()
        finished = flight.event.wait(timeout=timeout)
        perf.record_singleflight_wait((time.perf_counter() - t_wait) * 1000.0)
        if not finished:
            with database.read_snapshot(conn) as fallback_conn:
                t0 = time.perf_counter()
                value = _invoke_builder(builder, fallback_conn, pass_conn)
                perf.record_cache_miss((time.perf_counter() - t0) * 1000.0)
                return value
        if flight.error is not None:
            raise flight.error

        with _LOCK:
            still_valid = (
                not flight.stale
                and _USER_GENERATIONS.get(user_id, 0) == flight.user_gen
                and _GLOBAL_GENERATION == flight.global_gen
            )
        if still_valid:
            perf.record_cache_hit()
            return flight.value
        # Leader's result was superseded by a concurrent DB write; retry once on latest version.
        if attempt == 0:
            continue
        with database.read_snapshot(conn) as fallback_conn:
            t0 = time.perf_counter()
            value = _invoke_builder(builder, fallback_conn, pass_conn)
            perf.record_cache_miss((time.perf_counter() - t0) * 1000.0)
            return value

    with database.read_snapshot(conn) as fallback_conn:
        return _invoke_builder(builder, fallback_conn, pass_conn)


def invalidate_user(user_id):
    if not user_id:
        return
    with _LOCK:
        _USER_GENERATIONS[user_id] = _USER_GENERATIONS.get(user_id, 0) + 1
        keys = [key for key in _STORE if key[1] == user_id]
        for key in keys:
            _STORE.pop(key, None)


def clear_all():
    global _GLOBAL_GENERATION
    with _LOCK:
        _GLOBAL_GENERATION += 1
        _STORE.clear()
        _USER_GENERATIONS.clear()


def get_cache_stats():
    with _LOCK:
        return {
            "entries": len(_STORE),
            "max_entries": MAX_CACHE_ENTRIES,
            "inflight": len(_INFLIGHT),
        }
