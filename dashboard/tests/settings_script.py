"""The Python twins of settings_store's Lua scripts, which the fake Redis
cannot run. The one copy: every test that saves a setting registers it here.

Imported by its bare name, like fake_redis.
"""
from dashboard import settings_store

# dashboard_settings_store_tests.py fails when the Lua script's text no longer
# has this hash. Then read the script AND write_script below, make them agree,
# and only then update it.
SCRIPT_SHA256 = "075aae379d72ae64859d03c0757894b1f10e04a888d07a050a50fb49e8c089b0"


async def write_script(fake, keys, args):
    global_key, origin_key, rev_key = keys
    name, had, expected, delete, value, origin, channel = args
    if not await fake.hlen(global_key):
        return ["lost", ""]
    current = await fake.hget(global_key, name)
    if (had == "1") != (current is not None) or (current is not None and current != expected):
        return ["conflict", current or ""]
    if delete == "1":
        if current is not None and await fake.hlen(global_key) == 1:
            return ["last", current]
        await fake.hdel(global_key, name)
        await fake.hdel(origin_key, name)
    else:
        await fake.hset(global_key, name, value)
        await fake.hset(origin_key, name, origin)
    await fake.incr(rev_key)
    await fake.publish(channel, "x")
    return ["ok", ""]


# The same for the script that writes one server's override.
GUILD_SCRIPT_SHA256 = "f48698b1cc748fab431347437aa86374b769a0a6508838b2a3206e84d1643a8a"


async def guild_script(fake, keys, args):
    global_key, guild_key, rev_key = keys
    name, had, expected, delete, value, channel = args
    if not await fake.hlen(global_key):
        return ["lost", ""]
    current = await fake.hget(guild_key, name)
    if (had == "1") != (current is not None) or (current is not None and current != expected):
        return ["conflict", current or ""]
    if delete == "1":
        await fake.hdel(guild_key, name)
    else:
        await fake.hset(guild_key, name, value)
    await fake.incr(rev_key)
    await fake.publish(channel, "x")
    return ["ok", ""]


def register(fake):
    """Makes `fake` run the store's scripts. Returns `fake`."""
    fake.scripts[settings_store._WRITE_SCRIPT] = write_script
    fake.scripts[settings_store._GUILD_SCRIPT] = guild_script
    return fake
