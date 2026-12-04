"""Fixed-window rate limiting in Redis. If Redis is unreachable we fall back to a per-process
in-memory window (still limiting, just not shared between processes) and log the degradation."""
import logging
import threading
import time

import redis

from .config import get_settings

log = logging.getLogger("das.ratelimit")
_client = None
_mem: dict[str, tuple[int, float]] = {}
_lock = threading.Lock()


def get_redis():
    global _client
    if _client is None:
        _client = redis.Redis.from_url(get_settings().redis_url, socket_timeout=1.5, socket_connect_timeout=1.5)
    return _client


def hit(key: str, limit: int, window_seconds: int) -> bool:
    """Record one attempt. Returns True if the attempt is allowed."""
    bucket = f"rl:{key}:{int(time.time() // window_seconds)}"
    try:
        r = get_redis()
        pipe = r.pipeline()
        pipe.incr(bucket)
        pipe.expire(bucket, window_seconds + 5)
        count = pipe.execute()[0]
        return count <= limit
    except redis.RedisError as e:
        log.warning("redis unavailable for rate limiting, using in-memory fallback: %s", e)
        with _lock:
            now = time.time()
            count, exp = _mem.get(bucket, (0, now + window_seconds))
            if exp < now:
                count, exp = 0, now + window_seconds
            _mem[bucket] = (count + 1, exp)
            if len(_mem) > 10000:
                for k in [k for k, v in _mem.items() if v[1] < now]:
                    _mem.pop(k, None)
            return count + 1 <= limit


def redis_ok() -> bool:
    try:
        return bool(get_redis().ping())
    except redis.RedisError:
        return False
