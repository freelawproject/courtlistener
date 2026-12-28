"""Helpers for Redis connections, keys, semaphores, and locks."""

import logging
import time
import uuid
from contextlib import contextmanager
from typing import Any
lazy from collections.abc import Generator

from django.conf import settings
from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.core.cache.backends.redis import RedisCache
from redis.exceptions import RedisError
lazy from redis import Redis

logger = logging.getLogger(__name__)


@contextmanager
def suppress_redis_write_errors(what: str) -> Generator[None]:
    """Let the caller carry on when a best-effort Redis write fails.

    Wrap writes the response does not depend on, such as caches, stats
    counters and throttle history. When Redis is full it refuses every write
    with an OutOfMemoryError, and those writes should not turn a good response
    into a 500. Any other RedisError, such as a dropped connection, is skipped
    the same way.

    Keep reads and writes the caller needs (sessions, locks, claims) out of
    this block: a failure there must still raise. The failure is logged as a
    warning, so Sentry keeps it as a breadcrumb rather than an event.

    Args:
        what: A short description of the write, for the log message.
    """
    try:
        yield
    except RedisError:
        logger.warning(
            "Skipped best-effort Redis write: %s", what, exc_info=True
        )


class BestEffortWriteRedisCache(RedisCache):
    """A Redis cache backend whose writes never fail the caller.

    Use it, through its own CACHES alias, for caches whose callers already
    hold the value they are storing, such as django-waffle's flag cache:
    losing a write costs only a recomputation on the next read. When Redis
    refuses a write, add() returns False, set() returns None and set_many()
    reports every key as failed, all without raising. The async variants
    don't raise either, because Django runs them through these methods, but
    aset_many() always returns [], so it can't report which keys failed.

    Reads and deletes are not covered and still raise, so cache invalidation
    keeps failing loudly. Do not point sessions, locks or anything else the
    caller needs stored at an alias that uses this backend.
    """

    def add(
        self,
        key: Any,
        value: Any,
        timeout: Any = DEFAULT_TIMEOUT,
        version: int | None = None,
    ) -> bool:
        """Store the value if the key is unset; False if Redis refused it."""
        with suppress_redis_write_errors(f"cache add {key!r}"):
            return super().add(key, value, timeout, version)
        return False

    def set(
        self,
        key: Any,
        value: Any,
        timeout: Any = DEFAULT_TIMEOUT,
        version: int | None = None,
    ) -> None:
        """Store the value, skipping it if Redis refuses the write."""
        with suppress_redis_write_errors(f"cache set {key!r}"):
            super().set(key, value, timeout, version)

    def set_many(
        self,
        data: dict[Any, Any],
        timeout: Any = DEFAULT_TIMEOUT,
        version: int | None = None,
    ) -> list[Any]:
        """Store every value; return all keys as failed if Redis refused."""
        with suppress_redis_write_errors(f"cache set_many of {len(data)}"):
            return super().set_many(data, timeout, version)
        return list(data)


def get_redis_interface(
    db_name: str,
    decode_responses: bool = True,
) -> Redis:
    """Pick an existing redis connection from the global object.

    Args:
        db_name: The name of the database to use, as defined in our settings
        decode_responses: Whether to decode responses with utf-8. If you're
            putting binary data (like a picked object) into redis, don't try to decode
            it.

    Returns:
        Redis interface using django settings
    """
    return settings.REDIS_CLIENTS[f"{db_name}-{decode_responses}"]


def create_redis_semaphore(r: str | Redis, key: str, ttl: int) -> bool:
    """Use a redis key to create a semaphore with a specified TTL.

    The key is created atomically with SET NX, so if several processes race
    to create the same semaphore, exactly one of them gets True.

    Args:
        r: The Redis DB to connect to as a connection interface or str that
            can be handed off to get_redis_interface.
        key: The key to create
        ttl: How long the key should live in seconds.

    Returns:
        True if the key was created else False
    """
    if isinstance(r, str):
        r = get_redis_interface(r)

    # Normally, the semaphores created by this function would be manually
    # cleaned up by your code, but if you fail to do so, the expiration gives a
    # safety so that the semaphore *will* eventually go away even if our task,
    # server, whatever crashes. Redis doesn't do bools anymore, so use 1 as
    # True.
    return bool(r.set(key, 1, ex=ttl, nx=True))


def delete_redis_semaphore(r: str | Redis, key: str) -> None:
    """Delete a redis key.

    Args:
        r: The Redis DB to connect to as a connection interface or str that
            can be handed off to get_redis_interface.
        key: The key to delete
    """
    if isinstance(r, str):
        r = get_redis_interface(r)
    r.delete(key)


def make_update_pacer_case_id_key(court_id: str) -> str:
    """Make the key for updating a court's PACER case IDs."""
    return f"update.pacer_case_id:{court_id}"


def acquire_redis_lock(r: Redis, key: str, ttl: int) -> str:
    """Acquires a lock in Redis.

    This method attempts to acquire a lock with the given key and TTL in Redis.
    If the lock is already in use by another process, it retries until the
    lock is acquired.

    Args:
        r: The Redis DB to connect to as a connection interface.
        key: The key for the lock in Redis.
        ttl: Time-to-live for the lock in milliseconds.

    Returns:
        A unique identifier for the lock.
    """
    identifier = str(uuid.uuid4())
    while True:
        if r.set(key, identifier, nx=True, px=ttl):
            return identifier
        time.sleep(0.1)


def release_redis_lock(r: Redis, key: str, identifier: str) -> int:
    """Releases an atomic lock in Redis.

    This method releases the lock with the given key and identifier in Redis.
    It uses a Lua script to ensure the lock is released atomically if the
    identifier matches the current lock value.
    This prevents other processes from mistakenly releasing the lock.

    Args:
        r: The Redis DB to connect to as a connection interface.
        key: The key for the lock in Redis.
        identifier: The unique identifier for the lock.
    """
    # Lua script to release lock
    lua_script = """
    local lock_key = KEYS[1]
    local lock_value = ARGV[1]

    if redis.call("GET", lock_key) == lock_value then
        return redis.call("DEL", lock_key)
    else
        return 0
    end
    """
    return r.eval(lua_script, 1, key, identifier)


def hset_if_lock_held(
    r: Redis,
    lock_key: str,
    identifier: str,
    writes: list[tuple[str, str, str | int]],
) -> bool:
    """Atomically apply hash writes only if we still hold a lock.

    Use this for the writes made under a lock from acquire_redis_lock. The
    lock's TTL can expire while its holder is still working, letting another
    process acquire it. Writing through this function fences out the stale
    holder so it can't overwrite newer values. Either all the writes are
    applied or none are.

    :param r: The Redis DB to connect to as a connection interface.
    :param lock_key: The key of the lock in Redis.
    :param identifier: The identifier returned by acquire_redis_lock.
    :param writes: A list of (hash name, field, value) tuples to HSET.
    :return: True if the lock was held and the writes were applied, else
    False.
    """
    # KEYS[i] for i >= 2 is a hash name, and its field and value are in
    # ARGV[2i - 2] and ARGV[2i - 1].
    lua_script = """
    if redis.call("GET", KEYS[1]) ~= ARGV[1] then
        return 0
    end
    for i = 2, #KEYS do
        redis.call("HSET", KEYS[i], ARGV[2 * i - 2], ARGV[2 * i - 1])
    end
    return 1
    """
    keys = [lock_key] + [name for name, _, _ in writes]
    args = [identifier] + [
        arg for _, field, value in writes for arg in (field, value)
    ]
    return bool(r.eval(lua_script, len(keys), *keys, *args))
