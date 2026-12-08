"""Shared cache for read-only `gh` lookups (issue #35): `place.py`,
`quest.py`, `roadmap.py`, and `roadmap_cli.py` all call `gh` for the same
kind of data -- issue state, body, labels, dependency links. Every machine
doing that independently means duplicate rate-limit pressure and different
machines seeing different snapshots of the same repo at the same moment.

One named machine runs `gh` for the fleet. `LUPIN_GH_CANONICAL_FETCHER`
holds its hostname. Every other machine reads the cache while that
machine is online. On a miss, it returns a "no data yet" error and does
not call `gh`. If the named machine is draining, offline, or never
joined, the next machine reads the fleet registry, sees this, and
fetches. It publishes through the same shared lock, so the first machine
to get the lock answers for the whole fleet. If Redis is down, a machine
that is not the named machine never calls `gh`.

If the variable is unset or empty, no machine is named. A miss then takes
the lock. One machine fetches. A machine that cannot get the lock does not
fetch (see `cached_gh_json`).

Risk, stated rather than papered over: the setting is compared against
`machines.hostname()` (`socket.gethostname()`) with a plain `==`.
If that machine's hostname is ever reported differently -- a FQDN
(`host.local`) instead of the short name, or changed by whoever reimages
it -- this check silently stops matching and the pinned machine's own reads
stop fetching. The registry check in `_canonical_fetcher_live` no longer lets
that take the rest of the fleet down with it: the registry is keyed by the
name `join` wrote, so a hostname mismatch leaves the pinned machine looking
absent, which is the same signal as "not maintaining the cache", and the
other machines fetch live instead of showing nothing.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from typing import Any, Callable

import redis

from . import machines, slots_redis

PREFIX = slots_redis.PREFIX

# A few minutes: short enough that `place`/`quest` aren't deciding off data
# that's badly stale, long enough that a burst of lookups across machines
# within that window shares one fetch instead of each paying for their own.
CACHE_TTL = 300

# The lock picks which caller fetches one cache key. When no machine is
# named, a caller that loses waits LOCK_WAIT seconds, then gets the
# "in progress" error. The TTL is generous (2 min) because a
# paginated GraphQL fetch (comments, dependency links) can run several
# `gh api graphql` calls in a row; if a fetch ever runs past this, the lock
# just expires and a second fetch may start -- a harmless duplicate read,
# not a correctness problem.
LOCK_WAIT = 2.0
LOCK_TTL = 120.0
LOCK_POLL = 0.05

_REDIS_ERRORS = (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)

# KEYS[1] = lock key, ARGV[1] = holder. Delete the key only when it still
# holds this holder, so a lock that another caller took after our TTL ended
# stays. One EVAL: MULTI and WATCH are not on the fleet ACL list.
_RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def canonical_fetcher() -> str | None:
    """The hostname of the machine that runs `gh` for the fleet.

    Read from `LUPIN_GH_CANONICAL_FETCHER` on each call. Returns None when
    the variable is unset or empty. Then no machine is pinned.
    """
    return os.environ.get("LUPIN_GH_CANONICAL_FETCHER") or None


def _resolve(connection: dict | None) -> dict:
    """Fold `connection` (whatever a caller passed, if anything) into the
    fleet's configured Redis location -- `machines.resolve_connection`
    already knows how to do this (reads `~/.config/lupin/fleet.json`,
    falls back to localhost). Without this, a machine that never threaded
    a `connection` dict this deep would always miss the fleet's real Redis
    and talk to a local, empty one -- defeating the point of a shared cache.
    """
    connection = connection or {}
    return machines.resolve_connection(
        redis_host=connection.get("redis_host"),
        redis_port=connection.get("redis_port"),
        redis_username=connection.get("redis_username"),
        redis_password=connection.get("redis_password"),
    )


_AUTH_WARNED = False


def _call(func):
    """Run one cache command. Report a refused login once, then let the
    caller treat it as a cache miss. A refused login is an answer from
    Redis, not an outage, so the reader must not hide it.
    """
    global _AUTH_WARNED
    try:
        return slots_redis._call_with_retry(func)
    except redis.exceptions.AuthenticationError as exc:
        if not _AUTH_WARNED:
            _AUTH_WARNED = True
            print(
                "lupin: Redis refused the GitHub cache login. "
                f"Check {slots_redis.FLAG_SETTING}. {exc}",
                file=sys.stderr,
            )
        raise


def _client(connection: dict):
    return slots_redis._client(
        connection.get("redis_host"),
        connection.get("redis_port"),
        connection.get("redis_username"),
        connection.get("redis_password"),
    )


def _canonical_fetcher_live(connection: dict) -> bool:
    """Is the canonical fetcher maintaining the shared cache right now?

    Read from the fleet registry, not assumed. With no canonical fetcher
    set, nobody maintains the cache, so this returns False. A pinned host
    that is draining, offline, or never joined leaves the cache cold
    forever. This is the cold-cache case the module docstring names as a
    risk ("the fetch path goes cold fleet-wide ... it would show up as every
    caller's cache staying empty"); this check is what detects it.

    Returns True when the registry cannot be read: an unreadable registry
    is not evidence the fetcher is gone, and the conservative answer keeps
    the original behaviour rather than starting a fetch it cannot justify.
    """
    pinned = canonical_fetcher()
    if pinned is None:
        return False
    try:
        records = {record["name"]: record for record in machines.machines(connection, strict=True)}
    except Exception:
        return True
    record = records.get(pinned)
    return bool(record) and record.get("state") == "online"


def _fetch_and_publish(
    owner: str,
    name: str,
    cache_key: str,
    fetch_fn: Callable[[], tuple[Any, str | None]],
    client,
    *,
    single_flight: bool = False,
    lock_wait: float = LOCK_WAIT,
    lock_ttl: float = LOCK_TTL,
) -> tuple[Any, str | None]:
    """Run `fetch_fn` under the shared `gh-lock` key and publish the
    result. Only one machine fetches a given repo's key at a time, so the
    first one to win answers for the whole fleet and everyone else reads
    its answer from the cache instead of paying for a second `gh` call.

    When the lock is full and the cache is still empty, the caller fetches
    anyway. With `single_flight`, it returns a "fetch in progress" error
    instead, so no second `gh` call runs.
    """
    key = f"{PREFIX}gh-cache:{owner}/{name}:{cache_key}"
    # One lock for each cache key, so a fetch of one key never blocks
    # another key of the same repo. The lock is a plain key with a TTL, not
    # a slot: a slot keeps a `:max` key for ever, one for each issue number.
    lock_key = f"{PREFIX}gh-lock:{owner}/{name}:{cache_key}"
    # A new holder for each call. Two calls in one process must not have
    # the same holder, or one call can release the lock of the other.
    holder = uuid.uuid4().hex

    locked = False
    deadline = time.monotonic() + lock_wait
    try:
        while True:
            locked = bool(
                _call(
                    lambda: client.set(lock_key, holder, nx=True, px=int(lock_ttl * 1000))
                )
            )
            if locked or time.monotonic() >= deadline:
                break
            time.sleep(LOCK_POLL)
            # The other fetch can finish while we wait. Use its result at once.
            hit, cached, _redis_ok = _read_cache(client, key)
            if hit:
                return cached, None
    except _REDIS_ERRORS:
        return fetch_fn()

    # Read the cache again: the fetch we waited for may have just finished.
    # Without this, every caller that waits fetches `gh` a second time.
    hit, cached, _redis_ok = _read_cache(client, key)
    if hit:
        if locked:
            _release(client, lock_key, holder)
        return cached, None
    if not locked and single_flight:
        # Another fetch for this cache key is still running -- on the
        # canonical fetcher this is another `lupin` process on the same
        # machine, in the fallback case it is another machine. Without
        # `single_flight`, fetch anyway (a duplicate read is wasted work,
        # not a bug).
        return None, (
            f"a GitHub fetch for {cache_key} ({owner}/{name}) is in progress "
            "elsewhere; try again soon"
        )

    try:
        data, error = fetch_fn()
        if error:
            return data, error
        _write_cache(client, key, data)
        return data, None
    finally:
        if locked:
            _release(client, lock_key, holder)


def cached_gh_json(
    owner: str,
    name: str,
    cache_key: str,
    fetch_fn: Callable[[], tuple[Any, str | None]],
    *,
    connection: dict | None = None,
    lock_wait: float = LOCK_WAIT,
    lock_ttl: float = LOCK_TTL,
) -> tuple[Any, str | None]:
    """Return `fetch_fn()`'s result, either from the shared cache or from a
    live `gh` call. The canonical fetcher always fetches on a miss. Every
    other machine reads the cache while that fetcher is alive; when it is
    not (draining, offline, or never joined -- see `_canonical_fetcher_live`),
    this machine fetches too, and publishes, so the fleet still gets one
    shared snapshot. A machine never fetches when Redis is down and it is
    not the canonical fetcher.

    When `LUPIN_GH_CANONICAL_FETCHER` is unset or empty, a miss takes the
    per-key lock. The machine that gets the lock fetches. A machine that
    cannot get the lock reads the cache once more. If the cache is still
    empty, it returns a "fetch in progress" error and does not fetch.

    `fetch_fn` takes no arguments and returns `(data, error)`, the same
    shape every `gh`-calling function in this codebase already uses --
    callers wrap their real call in a closure. A result is cached only when
    `error` is falsy; a failed fetch is never cached, so the next caller
    (which might be able to reach `gh` where this one couldn't) gets a real
    retry instead of a cached failure.

    `lock_wait` is how long a caller waits for the lock. `lock_ttl` is how long
    the lock lasts. A slow `fetch_fn` needs both longer than its run time.
    """
    connection = _resolve(connection)
    client = _client(connection)
    key = f"{PREFIX}gh-cache:{owner}/{name}:{cache_key}"

    hit, cached, redis_ok = _read_cache(client, key)
    if hit:
        return cached, None

    pinned = canonical_fetcher()
    hostname = machines.hostname()
    canonical = hostname == pinned
    if not canonical:
        if not redis_ok:
            unpinned = "the canonical fetcher (LUPIN_GH_CANONICAL_FETCHER is unset)"
            return None, (
                f"the GitHub data cache is unreachable and this machine ({hostname}) "
                f"is not {pinned or unpinned}, so it cannot fetch directly"
            )
        if _canonical_fetcher_live(connection):
            return None, (
                f"no cached GitHub data yet for {cache_key} ({owner}/{name}); "
                f"only {pinned} fetches live data"
            )
        # Nobody is maintaining the cache, so fall through and fetch here.

    if not redis_ok:
        # Only the canonical fetcher reaches this with Redis down: it is
        # still the authority even when it cannot publish for anyone else
        # -- answer its own caller with a live fetch rather than failing a
        # command over a cache-layer outage.
        return fetch_fn()

    # Reached when this machine is pinned, or when the pinned machine is not
    # live, or when no machine is pinned. The lock lets one caller fetch.
    # Only with no pinned machine does a loser get an error, not a fetch.
    return _fetch_and_publish(
        owner, name, cache_key, fetch_fn, client, single_flight=pinned is None,
        lock_wait=lock_wait, lock_ttl=lock_ttl,
    )


def _release(client, lock_key: str, holder: str) -> None:
    try:
        _call(lambda: client.eval(_RELEASE_SCRIPT, 1, lock_key, holder))
    except _REDIS_ERRORS:
        pass  # The key expires after LOCK_TTL.


def _read_cache(client, key: str) -> tuple[bool, Any, bool]:
    try:
        raw = _call(lambda: client.get(key))
    except _REDIS_ERRORS:
        return False, None, False
    if raw is None:
        return False, None, True
    try:
        envelope = json.loads(raw)
        return True, envelope["data"], True
    except (json.JSONDecodeError, KeyError, TypeError):
        return False, None, True


def _write_cache(client, key: str, data: Any) -> None:
    try:
        _call(lambda: client.set(key, json.dumps({"data": data}), ex=CACHE_TTL))
    except _REDIS_ERRORS:
        pass  # best effort -- the canonical fetcher still has the live answer
