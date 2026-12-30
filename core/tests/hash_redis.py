"""The few Redis calls classes/feature_requests.py makes, in memory: a hash,
and a pipeline whose execute fails when the watched key changed, as redis-py's
does. Not a test module itself; import it by its bare name."""
from redis.exceptions import WatchError


class HashRedis:
    def __init__(self):
        self.data = {}          # key -> {field: value}
        self.writes = {}        # key -> how often it was written, for watch()

    async def hget(self, key, field):
        return self.data.get(key, {}).get(field)

    async def hgetall(self, key):
        return dict(self.data.get(key, {}))

    async def hset(self, key, field, value):
        self.data.setdefault(key, {})[field] = value
        self.writes[key] = self.writes.get(key, 0) + 1

    def pipeline(self, transaction=True):
        return _Pipeline(self)


class _Pipeline:
    def __init__(self, redis):
        self.redis = redis
        self.watched = None
        self.queued = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def watch(self, key):
        self.watched = (key, self.redis.writes.get(key, 0))

    async def hget(self, key, field):
        return await self.redis.hget(key, field)

    def multi(self):
        self.queued = []

    def hset(self, key, field, value):
        self.queued.append((key, field, value))

    async def execute(self):
        key, seen = self.watched
        if self.redis.writes.get(key, 0) != seen:
            raise WatchError("the watched key changed")
        for command in self.queued:
            await self.redis.hset(*command)
