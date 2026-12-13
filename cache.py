"""Thread-safe bounded in-process cache with Single-Flight and 3-layer staleness protection.

Layer 1: Global Flask after_request invalidation on mutating API calls.
Layer 2: Explicit invalidation on background sync / internal mutations.
Layer 3: Lightweight os.stat() fingerprint of SQLite DB + WAL files to catch
         any out-of-process edits, restores, or direct test DB writes.
"""

from collections import OrderedDict
import os
import threading
import time

import database
import perf

_MISSING = object()
_LOCK = threading.RLock()
_STORE = OrderedDict()  # (user_id, namespace) -> (fingerprint, value)
_INFLIGHT = {}  # (user_id, namespace) -> _InFlightCall
_USER_GENERATIONS = {}  # user_id -> int
_GLOBAL_GENERATION = 0
_THREAD_LOCAL = threading.local()

MAX_CACHE_ENTRIES = 128
SINGLEFLIGHT_WAIT_TIMEOUT_SECONDS = 30.0


class _InFlightCall:
    __slots__ = (
        "event",
        "fp_before",
        "user_gen",
        "global_gen",
        "value",
        "error",
        "stale",
    )

    def __init__(self, fp_before, user_gen, global_gen):
        self.event = threading.Event()
        self.fp_before = fp_before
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


def _stat_token(path, ignore_empty=False):
    try:
        st = os.stat(path)
        if ignore_empty and st.st_size == 0:
            return None
        return (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def get_db_fingerprint():
    db_path = database.DB_FILE
    return (
        db_path,
        _stat_token(db_path),
        _stat_token(f"{db_path}-wal", ignore_empty=True),
    )


def _store_put_locked(key, fp, value):
    _STORE[key] = (fp, value)
    _STORE.move_to_end(key)
    max_entries = max(1, int(MAX_CACHE_ENTRIES))
    while len(_STORE) > max_entries:
        _STORE.popitem(last=False)


def get(user_id, namespace):
    if not user_id:
        return _MISSING
    fp = get_db_fingerprint()
    key = (user_id, namespace)
    with _LOCK:
        entry = _STORE.get(key)
        if entry is None:
            return _MISSING
        cached_fp, value = entry
        if cached_fp != fp:
            _STORE.pop(key, None)
            return _MISSING
        _STORE.move_to_end(key)
        perf.record_cache_hit()
        return value


def get_or_set(user_id, namespace, builder, use_cache=True, wait_timeout=None):
    if not use_cache or not user_id:
        t0 = time.perf_counter()
        value = builder()
        perf.record_cache_miss((time.perf_counter() - t0) * 1000.0)
        return value

    key = (user_id, namespace)
    active = _active_keys()
    # Prevent self-deadlock on re-entrant calls to the exact same key on the same thread.
    if key in active:
        t0 = time.perf_counter()
        value = builder()
        perf.record_cache_miss((time.perf_counter() - t0) * 1000.0)
        return value

    timeout = SINGLEFLIGHT_WAIT_TIMEOUT_SECONDS if wait_timeout is None else float(wait_timeout)

    for attempt in range(2):
        fp_before = get_db_fingerprint()
        is_leader = False
        with _LOCK:
            entry = _STORE.get(key)
            if entry is not None and entry[0] == fp_before:
                _STORE.move_to_end(key)
                perf.record_cache_hit()
                return entry[1]
            if entry is not None:
                _STORE.pop(key, None)

            flight = _INFLIGHT.get(key)
            if flight is None:
                user_gen = _USER_GENERATIONS.get(user_id, 0)
                global_gen = _GLOBAL_GENERATION
                flight = _InFlightCall(fp_before, user_gen, global_gen)
                _INFLIGHT[key] = flight
                is_leader = True

        if not is_leader:
            t_wait = time.perf_counter()
            finished = flight.event.wait(timeout=timeout)
            perf.record_singleflight_wait((time.perf_counter() - t_wait) * 1000.0)
            if not finished:
                # Waiter timed out waiting on a slow leader: compute independently instead of hanging.
                t0 = time.perf_counter()
                value = builder()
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
            if still_valid and get_db_fingerprint() == flight.fp_before:
                perf.record_cache_hit()
                return flight.value
            # Leader's result became stale during computation; retry once for fresh data.
            if attempt == 0:
                continue
            t0 = time.perf_counter()
            value = builder()
            perf.record_cache_miss((time.perf_counter() - t0) * 1000.0)
            return value

        # Leader executes builder outside _LOCK so other users and nested keys run concurrently.
        active.add(key)
        try:
            t0 = time.perf_counter()
            value = builder()
            build_ms = (time.perf_counter() - t0) * 1000.0
            perf.record_cache_miss(build_ms)

            fp_after = get_db_fingerprint()
            with _LOCK:
                is_fresh = (
                    _USER_GENERATIONS.get(user_id, 0) == flight.user_gen
                    and _GLOBAL_GENERATION == flight.global_gen
                    and fp_after == flight.fp_before
                )
                flight.value = value
                flight.stale = not is_fresh
                if is_fresh:
                    _store_put_locked(key, fp_after, value)
            return value
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            active.discard(key)
            with _LOCK:
                if _INFLIGHT.get(key) is flight:
                    _INFLIGHT.pop(key, None)
            flight.event.set()

    # Defensive fallback (loop always returns or raises)
    return builder()


def invalidate_user(user_id):
    if not user_id:
        return
    with _LOCK:
        _USER_GENERATIONS[user_id] = _USER_GENERATIONS.get(user_id, 0) + 1
        keys = [key for key in _STORE if key[0] == user_id]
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
