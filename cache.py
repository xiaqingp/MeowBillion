"""Thread-safe in-process cache with user scoping and 3-layer staleness protection.

Layer 1: Global Flask after_request invalidation on mutating API calls.
Layer 2: Explicit invalidation on background sync / internal mutations.
Layer 3: Lightweight os.stat() fingerprint of SQLite DB + WAL files to catch
         any out-of-process edits, restores, or direct test DB writes.
"""

import os
import threading
import time
import database
import perf

_MISSING = object()
_LOCK = threading.RLock()
_STORE = {}  # (user_id, namespace) -> (fingerprint, value)
_USER_GENERATIONS = {}  # user_id -> int
_GLOBAL_GENERATION = 0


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


def get(user_id, namespace):
    if not user_id:
        return _MISSING
    fp = get_db_fingerprint()
    with _LOCK:
        entry = _STORE.get((user_id, namespace))
        if entry is None:
            return _MISSING
        cached_fp, value = entry
        if cached_fp != fp:
            _STORE.pop((user_id, namespace), None)
            return _MISSING
        perf.record_cache_hit()
        return value


def get_or_set(user_id, namespace, builder, use_cache=True):
    if not use_cache or not user_id:
        t0 = time.perf_counter()
        value = builder()
        perf.record_cache_miss((time.perf_counter() - t0) * 1000.0)
        return value

    fp_before = get_db_fingerprint()
    with _LOCK:
        entry = _STORE.get((user_id, namespace))
        if entry is not None and entry[0] == fp_before:
            perf.record_cache_hit()
            return entry[1]
        user_gen = _USER_GENERATIONS.get(user_id, 0)
        global_gen = _GLOBAL_GENERATION

    t0 = time.perf_counter()
    value = builder()
    build_ms = (time.perf_counter() - t0) * 1000.0
    perf.record_cache_miss(build_ms)

    fp_after = get_db_fingerprint()
    with _LOCK:
        if (
            _USER_GENERATIONS.get(user_id, 0) == user_gen
            and _GLOBAL_GENERATION == global_gen
            and fp_after == fp_before
        ):
            _STORE[(user_id, namespace)] = (fp_after, value)
    return value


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
