"""An in-memory async stand-in for `redis.asyncio.Redis(decode_responses=True)`,
with the commands the dashboard uses. Return values follow redis-py's, so a
test that passes here means the same against a server.

Time is a clock the test moves (`FakeRedis(clock=...)`), so expiry needs no
sleeping. A Lua script cannot run here: register a Python function for its
exact text in `fake.scripts`, called as `function(fake, keys, args)`; its
return value is what eval gives back.
"""
import fnmatch
import inspect
import time

from redis.exceptions import DataError, ResponseError, WatchError


def _text(value) -> str:
    """What redis-py would send and give back: str, or an error for the types
    it refuses."""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DataError(f"Invalid input of type: {type(value).__name__!r}")
    return repr(value)


def _entry_id(text: str, last: int) -> tuple:
    """A stream id as (ms, seq); a bare ms takes `last` as its seq."""
    ms, _, seq = text.partition("-")
    return int(ms), int(seq) if seq else last


class FakeRedis:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.data = {}          # key -> str, dict (hash), list, set or _Stream
        self.expires = {}       # key -> the clock's time it goes
        self.versions = {}      # key -> writes, for watch()
        self.published = []     # (channel, message)
        self.scripts = {}       # script text -> function(fake, keys, args)

    # --- keys -----------------------------------------------------------------
    def _get(self, name, kind=None):
        name = _text(name)
        if name in self.expires and self.clock() >= self.expires[name]:
            del self.data[name], self.expires[name]
            self._changed(name)
        value = self.data.get(name)
        if value is not None and kind is not None and type(value) is not kind:
            raise ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")
        return value

    def _changed(self, name):
        self.versions[name] = self.versions.get(name, 0) + 1

    def _make(self, name, kind):
        value = self._get(name, kind)
        if value is None:
            value = self.data[_text(name)] = kind()
        self._changed(_text(name))
        return value

    def _drop_empty(self, name):
        name = _text(name)
        if name in self.data and not isinstance(self.data[name], (str, _Stream)) and not self.data[name]:
            del self.data[name]
            self.expires.pop(name, None)

    async def delete(self, *names):
        count = 0
        for name in names:
            if self._get(name) is not None:
                del self.data[_text(name)]
                self.expires.pop(_text(name), None)
                self._changed(_text(name))
                count += 1
        return count

    async def exists(self, *names):
        return sum(self._get(name) is not None for name in names)

    async def expire(self, name, seconds, gt=False):
        if self._get(name) is None:
            return False
        # GT: only ever later; a key with no expiry counts as never ending.
        if gt and self.expires.get(_text(name), float("inf")) >= self.clock() + seconds:
            return False
        self.expires[_text(name)] = self.clock() + seconds
        self._changed(_text(name))
        return True

    async def pttl(self, name):
        if self._get(name) is None:
            return -2
        if _text(name) not in self.expires:
            return -1
        return int((self.expires[_text(name)] - self.clock()) * 1000)

    async def ttl(self, name):
        ms = await self.pttl(name)
        return ms if ms < 0 else (ms + 500) // 1000

    async def scan_iter(self, match=None, count=None):
        for name in list(self.data):
            if self._get(name) is not None and (match is None or fnmatch.fnmatchcase(name, match)):
                yield name

    async def keys(self, pattern="*"):
        return [name async for name in self.scan_iter(match=pattern)]

    async def ping(self):
        return True

    # --- strings --------------------------------------------------------------
    async def get(self, name):
        return self._get(name, str)

    async def strlen(self, name):
        return len((self._get(name, str) or "").encode("utf-8", "surrogatepass"))

    async def mget(self, keys, *args):
        names = ([keys] if isinstance(keys, str) else list(keys)) + list(args)
        return [value if isinstance(value := self._get(name), str) else None for name in names]

    async def set(self, name, value, ex=None, px=None, nx=False, xx=False, keepttl=False, get=False):
        old = self._get(name, str if get else None)
        value, name = _text(value), _text(name)
        if (nx and old is not None) or (xx and old is None):
            return old if get else None
        for seconds in (ex, None if px is None else px / 1000):
            if seconds is not None and seconds <= 0:
                raise ResponseError("invalid expire time in 'set' command")
        self.data[name] = value
        if ex is not None or px is not None:
            self.expires[name] = self.clock() + (ex if ex is not None else px / 1000)
        elif not keepttl:
            self.expires.pop(name, None)
        self._changed(name)
        return old if get else True

    async def getdel(self, name):
        value = self._get(name, str)
        if value is not None:
            await self.delete(name)
        return value

    async def incrby(self, name, amount=1):
        try:
            value = int(self._get(name, str) or 0) + amount
        except ValueError:
            raise ResponseError("value is not an integer or out of range") from None
        self.data[_text(name)] = str(value)   # keeps the key's expiry
        self._changed(_text(name))
        return value

    async def incr(self, name, amount=1):
        return await self.incrby(name, amount)

    # --- hashes ---------------------------------------------------------------
    async def hget(self, name, key):
        return (self._get(name, dict) or {}).get(_text(key))

    async def hmget(self, name, keys, *args):
        names = ([keys] if isinstance(keys, str) else list(keys)) + list(args)
        return [(self._get(name, dict) or {}).get(_text(key)) for key in names]

    async def hset(self, name, key=None, value=None, mapping=None, items=None):
        pairs = ([] if key is None else [(key, value)]) + list((mapping or {}).items())
        pairs += list(zip(items[::2], items[1::2])) if items else []
        if not pairs:
            raise DataError("'hset' with no key value pairs")
        pairs = [(_text(k), _text(v)) for k, v in pairs]
        fields = self._make(name, dict)
        added = len({k for k, _ in pairs} - fields.keys())
        fields.update(pairs)
        return added

    async def hsetnx(self, name, key, value):
        if await self.hexists(name, key):
            return 0
        return await self.hset(name, key, value)

    async def hgetall(self, name):
        return dict(self._get(name, dict) or {})

    async def hdel(self, name, *keys):
        fields = self._get(name, dict) or {}
        count = sum(fields.pop(_text(key), None) is not None for key in keys)
        if count:
            self._changed(_text(name))
            self._drop_empty(name)
        return count

    async def hlen(self, name):
        return len(self._get(name, dict) or {})

    async def hexists(self, name, key):
        return _text(key) in (self._get(name, dict) or {})

    async def hkeys(self, name):
        return list(self._get(name, dict) or {})

    async def hvals(self, name):
        return list((self._get(name, dict) or {}).values())

    async def hincrby(self, name, key, amount=1):
        value = int(await self.hget(name, key) or 0) + amount
        await self.hset(name, key, value)
        return value

    async def hincrbyfloat(self, name, key, amount=1.0):
        try:
            value = float(await self.hget(name, key) or 0) + amount
        except ValueError:
            raise ResponseError("hash value is not a float") from None
        await self.hset(name, key, value)
        return value

    # --- sorted sets -----------------------------------------------------------
    async def zadd(self, name, mapping):
        members = self._make(name, _Sorted)
        added = len({_text(k) for k in mapping} - members.keys())
        members.update({_text(k): float(v) for k, v in mapping.items()})
        return added

    async def zrem(self, name, *members):
        stored = self._get(name, _Sorted) or {}
        count = sum(stored.pop(_text(member), None) is not None for member in members)
        if count:
            self._changed(_text(name))
            self._drop_empty(name)
        return count

    async def zcard(self, name):
        return len(self._get(name, _Sorted) or {})

    async def zrange(self, name, start, end, withscores=False):
        stored = self._get(name, _Sorted) or {}
        ordered = self._span(sorted(stored.items(), key=lambda item: (item[1], item[0])), start, end)
        return ordered if withscores else [member for member, _ in ordered]

    async def zrangebyscore(self, name, min, max):
        return [member for member, score in await self.zrange(name, 0, -1, withscores=True)
                if float(min) <= score <= float(max)]

    async def zrevrange(self, name, start, end):
        stored = self._get(name, _Sorted) or {}
        ordered = sorted(stored, key=lambda member: (stored[member], member), reverse=True)
        return self._span(ordered, start, end)

    # --- sets -----------------------------------------------------------------
    async def sadd(self, name, *values):
        members = self._make(name, set)
        added = {_text(v) for v in values} - members
        members.update(added)
        return len(added)

    async def srem(self, name, *values):
        members = self._get(name, set) or set()
        gone = {_text(v) for v in values} & members
        members.difference_update(gone)
        self._changed(_text(name))
        self._drop_empty(name)
        return len(gone)

    async def smembers(self, name):
        return set(self._get(name, set) or ())

    async def scard(self, name):
        return len(self._get(name, set) or ())

    async def sscan_iter(self, name, match=None, count=None):
        for member in list(self._get(name, set) or ()):
            if match is None or fnmatch.fnmatchcase(member, match):
                yield member

    async def sismember(self, name, value):
        return int(_text(value) in (self._get(name, set) or ()))

    # --- lists ----------------------------------------------------------------
    async def lpush(self, name, *values):
        values = [_text(v) for v in values]
        items = self._make(name, list)
        items[:0] = values[::-1]
        return len(items)

    async def rpush(self, name, *values):
        values = [_text(v) for v in values]
        items = self._make(name, list)
        items.extend(values)
        return len(items)

    @staticmethod
    def _span(items, start, end):
        """Redis's inclusive range, negative from the end."""
        size = len(items)
        start = max(start + size if start < 0 else start, 0)
        end = end + size if end < 0 else end
        return items[start:end + 1] if end >= 0 else []

    async def lrange(self, name, start, end):
        return self._span(self._get(name, list) or [], start, end)

    async def ltrim(self, name, start, end):
        items = self._get(name, list)
        if items is not None:
            items[:] = self._span(items, start, end)
            self._changed(_text(name))
            self._drop_empty(name)
        return True

    async def llen(self, name):
        return len(self._get(name, list) or [])

    # --- streams --------------------------------------------------------------
    async def xadd(self, name, fields, id="*", maxlen=None, approximate=True):
        if not fields:
            raise DataError("XADD fields must be a non-empty dict")
        fields = {_text(k): _text(v) for k, v in fields.items()}
        stream = self._make(name, _Stream)
        if id == "*":
            ms = max(int(self.clock() * 1000), stream.last[0])
            new = (ms, stream.last[1] + 1 if ms == stream.last[0] else 0)
        else:
            new = _entry_id(id, 0)
            if new <= stream.last:
                raise ResponseError("The ID specified in XADD is equal or smaller than the target")
        stream.last = new
        stream.entries.append((new, fields))
        if maxlen is not None:
            # A server trims "approximately" and may keep more; never fewer.
            del stream.entries[:max(0, len(stream.entries) - maxlen)]
        return "%d-%d" % new

    def _between(self, name, low, high):
        stream = self._get(name, _Stream)
        entries = stream.entries if stream else []

        def inside(entry_id):
            if low != "-":
                bound = _entry_id(low.lstrip("("), 0)
                if entry_id < bound or (low.startswith("(") and entry_id == bound):
                    return False
            if high != "+":
                bound = _entry_id(high.lstrip("("), 2 ** 64)
                if entry_id > bound or (high.startswith("(") and entry_id == bound):
                    return False
            return True

        return [("%d-%d" % entry_id, dict(fields)) for entry_id, fields in entries if inside(entry_id)]

    async def xrange(self, name, min="-", max="+", count=None):
        return self._between(name, min, max)[:count]

    async def xrevrange(self, name, max="+", min="-", count=None):
        return self._between(name, min, max)[::-1][:count]

    async def xlen(self, name):
        stream = self._get(name, _Stream)
        return len(stream.entries) if stream else 0

    async def xread(self, streams, count=None, block=None):
        """Never blocks: what is there now, or []."""
        found = []
        for name, after in streams.items():
            if after == "$":
                continue
            entries = self._between(name, "(" + after, "+")[:count]
            if entries:
                found.append([_text(name), entries])
        return found

    # --- the rest ---------------------------------------------------------------
    async def publish(self, channel, message):
        self.published.append((_text(channel), _text(message)))
        return 0

    async def eval(self, script, numkeys, *keys_and_args):
        function = self.scripts.get(script)
        if function is None:
            raise ResponseError("no Python function is registered for this script in fake.scripts")
        values = [_text(v) for v in keys_and_args]
        result = function(self, values[:numkeys], values[numkeys:])
        return await result if inspect.isawaitable(result) else result

    def pipeline(self, transaction=True):
        return FakePipeline(self)

    async def aclose(self):
        pass


class _Sorted(dict):
    """A sorted set: member -> score."""


class _Stream:
    def __init__(self):
        self.entries = []
        self.last = (0, 0)


class FakePipeline:
    """Commands are queued without await and run by execute(). After watch()
    they run at once until multi(), and execute() raises WatchError if a
    watched key was written meanwhile, as redis-py does."""

    def __init__(self, client):
        self.client = client
        self.queue = []
        self.watched = {}
        self.immediate = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.reset()

    async def reset(self):
        self.queue, self.watched, self.immediate = [], {}, False

    async def watch(self, *names):
        for name in names:
            self.client._get(name)
            self.watched[_text(name)] = self.client.versions.get(_text(name), 0)
        self.immediate = True
        return True

    async def unwatch(self):
        self.watched, self.immediate = {}, False
        return True

    def multi(self):
        self.immediate = False

    def __getattr__(self, command):
        method = getattr(self.client, command)

        def queue(*args, **kwargs):
            if self.immediate:
                return method(*args, **kwargs)
            self.queue.append((method, args, kwargs))
            return self

        return queue

    async def execute(self, raise_on_error=True):
        try:
            for name, version in self.watched.items():
                self.client._get(name)
                if self.client.versions.get(name, 0) != version:
                    raise WatchError("Watched variable changed.") from None
            results = []
            for method, args, kwargs in self.queue:
                try:
                    results.append(await method(*args, **kwargs))
                except ResponseError as exc:
                    results.append(exc)
            if raise_on_error:
                for result in results:
                    if isinstance(result, ResponseError):
                        raise result
            return results
        finally:
            await self.reset()
