"""Small key-value store that survives a deploy: Upstash Redis over its REST API.

Optional. Without UPSTASH_REDIS_REST_URL and UPSTASH_REDIS_REST_TOKEN every read says
"not there" and every write does nothing, so callers keep their own memory / file copy
and behave as before. The same goes for an outage: nothing here raises, and after a
failure the store is left alone for RETRY_AFTER_S so a plan never waits on it twice.

Values are JSON, deflated and base64'd (Redis values travel as JSON strings). Never
pickle: what comes back is data, not code.
"""
from __future__ import annotations

import base64
import concurrent.futures
import json
import logging
import os
import threading
import time
import zlib

import requests

log = logging.getLogger("windroute.store")

PREFIX = "brg1:"               # a new number abandons every old value at once
TIMEOUT_S = (2, 5)             # connect, read
RETRY_AFTER_S = 60.0
MAX_VALUE_BYTES = 3_000_000    # bigger values aren't worth the free plan's room
MAX_UNPACKED_BYTES = 40_000_000
CHECK_IN_S = 24 * 3600.0       # Upstash deletes a free database after ~30 idle days
_down_until = 0.0
_last_use = 0.0
_lock = threading.Lock()
_writer = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="store")


def _config():
    url = os.environ.get("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "").strip()
    return (url, token) if token and url.startswith("https://") else None


def enabled() -> bool:
    return _config() is not None


def down() -> bool:
    """Set up, but the last try failed (wrong token, over the limit, outage)."""
    return enabled() and time.monotonic() < _down_until


def _send(commands: list):
    """The answers to these Redis commands, or None (off, down, or refused)."""
    global _down_until, _last_use
    cfg = _config()
    if cfg is None or not commands or time.monotonic() < _down_until:
        return None
    try:
        r = requests.post(cfg[0] + "/pipeline", json=commands, timeout=TIMEOUT_S,
                          headers={"Authorization": f"Bearer {cfg[1]}"},
                          allow_redirects=False)
        if r.status_code != 200:
            raise ValueError(f"HTTP {r.status_code}")
        answers = r.json()
        if len(answers) != len(commands):
            raise ValueError("answer doesn't match the request")
        refused = next((a["error"] for a in answers if "error" in a), None)
        if refused:                                      # over the limit, full, bad command
            raise ValueError(str(refused)[:120])
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        # a requests error can quote the URL: log its type only
        why = str(exc) if type(exc) is ValueError else type(exc).__name__
        log.warning("storage unavailable for %.0f s: %s", RETRY_AFTER_S, why)
        with _lock:
            _down_until = time.monotonic() + RETRY_AFTER_S
        return None
    _last_use = time.time()
    return [a.get("result") for a in answers]


def _pack(value) -> str:
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(zlib.compress(raw, 6)).decode("ascii")


def _unpack(text):
    if not isinstance(text, str):
        return None
    try:
        d = zlib.decompressobj()
        raw = d.decompress(base64.b64decode(text), MAX_UNPACKED_BYTES)
        return json.loads(raw) if d.eof else None
    except (ValueError, zlib.error):
        return None


def _set_commands(items, ttl_s) -> list:
    cmds = []
    for k, v in items.items():
        text = _pack(v)
        if len(text) > MAX_VALUE_BYTES:
            log.warning("not stored, too big: %s (%d KB)", k.split(":")[0], len(text) // 1024)
            continue
        cmds.append(["SET", PREFIX + k, text] + (["EX", int(ttl_s)] if ttl_s else []))
    return cmds


def put_many(items: dict, ttl_s: float | None = None) -> bool:
    """Store {key: JSON-able value}, each for `ttl_s` (None = for good)."""
    return enabled() and _send(_set_commands(items, ttl_s)) is not None


def put_later(items: dict, ttl_s: float | None = None):
    """`put_many` in the background, in order, so nobody waits for it. The values are
    read now: changing them afterwards doesn't change what's stored."""
    if enabled():
        _writer.submit(_send, _set_commands(items, ttl_s))


def later(fn):
    """Run a storage job in the background, in order."""
    _writer.submit(fn)


def put(key: str, value, ttl_s: float | None = None) -> bool:
    return put_many({key: value}, ttl_s)


def get_many(keys) -> dict:
    """{key: value} for those that are there (one command however many keys)."""
    keys = list(keys)
    if not keys or not enabled():
        return {}
    got = _send([["MGET", *(PREFIX + k for k in keys)]])
    if not got or not isinstance(got[0], list):
        return {}
    out = {k: _unpack(t) for k, t in zip(keys, got[0])}
    return {k: v for k, v in out.items() if v is not None}


def get(key: str):
    return get_many([key]).get(key)


def push(key: str, item: str, keep: int) -> bool:
    """Put a short string at the front of a list, which keeps the newest `keep`."""
    k = PREFIX + key
    return _send([["LREM", k, 0, item], ["LPUSH", k, item],
                  ["LTRIM", k, 0, keep - 1]]) is not None


def newest(key: str, n: int) -> list:
    got = _send([["LRANGE", PREFIX + key, 0, n - 1]])
    return got[0] if got and isinstance(got[0], list) else []


def check_in():
    """Keep an otherwise idle free database from being deleted: one tiny write a day, in
    the background. Costs nothing to call on every request."""
    global _last_use
    if time.time() - _last_use < CHECK_IN_S or not enabled():
        return
    _last_use = time.time()                    # one try a day per process, even if it fails
    threading.Thread(target=put, args=("alive", int(time.time())), daemon=True).start()
