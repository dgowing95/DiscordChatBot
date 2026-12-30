"""Who may use the dashboard (docs/admin-plan.md, section 5): the Discord
sign-in, the sessions, `can()` / `require()` and the sign-in rate limits.

**Sessions** are in Redis, not in a signed cookie, so signing out or removing
someone from DASHBOARD_ADMINS ends their access at once and there is no
signing key to manage. The cookie holds a random id and Redis only its
SHA-256. The admin list is checked on every request.

**Polling must not keep a session alive.** Every signed-in page asks for the
bot's state every few seconds; if that counted as use, a tab left open would
never reach the idle timeout. A route HTMX polls uses `require(..., poll=True)`.

**The sign-in** asks Discord for `identify` only, keeps the user's id, name and
avatar, and throws the token away. It sends `state` and PKCE (S256). The state
is also set as a short cookie, so a sign-in only finishes in the browser that
started it.

**Rate limits** are there to bound what a stranger can make this service and
Discord do, without letting them lock the operators out:

- /login and /auth/callback count apart. A callback counts only after its state
  checked out, so a junk one costs one Redis read at most and counts nothing.
- A visitor gets a limit of their own (30) only when trusted proxies are set and
  the address found is a public one that is not a proxy. IPv6 counts by its /64,
  which is what one visitor is given.
- Everyone else shares one high limit (6000): with no proxies set, or no usable
  address forwarded, a low one would let any visitor use up everybody's. A state
  is about 1 KB for 10 minutes, so this still bounds Redis.
- Once Discord has said who it is, 10 per account.
- Token requests to Discord stop for a while after its token endpoint answers
  429. That pause is the protection: Discord blocks an address that gets too
  many refused requests, and the bot may share this one. A 429 from the user
  endpoint is about one visitor's own token, so it pauses nobody else.
- Token requests also have a cap, every visitor together, the same size as the
  shared limit (6000). It is only a backstop. A lower one would be the cheap
  way to lock the operators out.
- Locking the operators out is expensive, not impossible. With trusted proxies
  set it takes hundreds of addresses. Without them everyone shares one limit,
  so about 20 requests a second do it. Existing sessions keep working.

This module never imports dashboard.app: app imports it.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import re
import secrets
from dataclasses import asdict, dataclass
from urllib.parse import urlencode, urlsplit

import httpx2
from fastapi import HTTPException, Request

from classes import admin_protocol

from dashboard import config, redis_store

log = logging.getLogger("dashboard.auth")

AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
TOKEN_URL = "https://discord.com/api/oauth2/token"
ME_URL = "https://discord.com/api/users/@me"
AVATAR_URL = "https://cdn.discordapp.com/avatars/{id}/{hash}.png?size=64"

STATE_TTL_SECONDS = 600
RATE_WINDOW_SECONDS = 300
RATE_PER_ADDRESS = 30
RATE_OVERALL = 6000     # everyone without a counter of their own, together
RATE_PER_ID = 10
RATE_TOKENS = RATE_OVERALL  # requests for a token, from all visitors together
PAUSE_DEFAULT_SECONDS = 60  # after a 429 that does not say how long
PAUSE_MAX_SECONDS = 600
NEXT_MAX = 1000

_AVATAR_RE = re.compile(r"(a_)?[0-9a-f]{32}")
_ID_RE = re.compile(r"[1-9][0-9]{4,24}")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,100}")


@dataclass(frozen=True)
class User:
    id: str
    name: str
    avatar: str     # a full image address on Discord's CDN, or ""


@dataclass
class Session:
    user: User
    csrf: str
    created: float
    seen: float
    token: str      # the cookie's value; never stored or logged


class SignedOut(Exception):
    """The request needs a session and has none. app.py turns it into the
    redirect to /login."""


class DiscordError(Exception):
    """Discord did not give what the sign-in needs."""


class DiscordBusy(DiscordError):
    """Discord answered 429."""


# --- who is asking ---------------------------------------------------------------
def _address(text: str):
    try:
        # Without the "%zone" of an IPv6 address: it is any text, of any length.
        address = ipaddress.ip_address(text.strip().split("%")[0])
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _trusted(address) -> bool:
    return address is not None and any(address in net for net in config.current().trusted_proxies)


def client_ip(request: Request) -> str:
    """The visitor's address. X-Forwarded-For is read only when the direct peer
    is a trusted proxy, from the right: each proxy appends what it saw, and
    everything left of the first untrusted address is whatever the visitor
    chose to send."""
    peer = request.client.host if request.client else ""
    if not _trusted(_address(peer)):
        return peer
    forwarded = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
    found = peer
    for entry in reversed(forwarded):
        address = _address(entry)
        if address is None:
            break
        found = str(address)
        if not _trusted(address):
            break
    return found


def can(user: User, action: str, guild_id: str | None = None) -> bool:
    """The one permission check (plan, 5.3). Today anyone in the admin list may
    do anything; a read-only role or a server's own admins would be added
    here."""
    return user.id in config.current().admins


# --- sessions --------------------------------------------------------------------
def _session_key(token: str) -> str:
    return admin_protocol.session_key(redis_store.instance(), hashlib.sha256(token.encode()).hexdigest())


def _ttl(created: float, now: float) -> int:
    settings = config.current()
    return max(1, int(min(settings.idle_seconds, created + settings.max_seconds - now)))


def _stored(session: Session) -> str:
    return json.dumps({"user": asdict(session.user), "csrf": session.csrf,
                       "created": session.created, "seen": session.seen})


async def create_session(user: User) -> Session:
    now = redis_store.now()
    session = Session(user, secrets.token_urlsafe(32), now, now, secrets.token_urlsafe(32))
    await redis_store.redis().set(_session_key(session.token), _stored(session), ex=_ttl(now, now))
    return session


async def delete_session(token: str) -> None:
    await redis_store.redis().delete(_session_key(token))


async def _read_session(token: str) -> Session | None:
    data = await redis_store.get_json(_session_key(token))
    if data is None:
        return None
    try:
        session = Session(User(**data["user"]), str(data["csrf"]), float(data["created"]),
                          float(data["seen"]), token)
    except (KeyError, TypeError, ValueError):
        return None
    settings, now = config.current(), redis_store.now()
    expired = now - session.seen >= settings.idle_seconds or now - session.created >= settings.max_seconds
    if expired or session.user.id not in settings.admins:
        await delete_session(token)
        return None
    return session


async def load_session(request: Request) -> Session | None:
    """The request's session, or None. Read once per request and kept on it."""
    if not hasattr(request.state, "session"):
        token = request.cookies.get(config.current().cookie_name, "")
        request.state.session = await _read_session(token) if _TOKEN_RE.fullmatch(token) else None
    return request.state.session


async def touch(session: Session) -> None:
    """Records use. `xx`: a sign-out that happened meanwhile must stay."""
    session.seen = redis_store.now()
    await redis_store.redis().set(_session_key(session.token), _stored(session),
                                  ex=_ttl(session.created, session.seen), xx=True)


def require(action: str, *, guild: bool = False, poll: bool = False):
    """The dependency every page uses: `user = Depends(require("settings.read"))`.

    guild=True takes the server id from the path parameter `guild_id`.
    poll=True is for a route HTMX asks on a timer: it does not count as use."""
    async def dependency(request: Request) -> User:
        session = await load_session(request)
        if session is None:
            raise SignedOut()
        guild_id = None
        if guild:
            guild_id = request.path_params.get("guild_id", "")
            if not _ID_RE.fullmatch(guild_id):
                raise HTTPException(404)
        if not can(session.user, action, guild_id):
            raise HTTPException(403)
        if not poll:
            await touch(session)
        return session.user

    return dependency


def set_cookie(response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(name, value, max_age=max_age, path="/", httponly=True, samesite="lax",
                        secure=config.current().secure)


def clear_cookie(response, name: str) -> None:
    response.delete_cookie(name, path="/", httponly=True, samesite="lax", secure=config.current().secure)


# --- rate limits -------------------------------------------------------------------
async def within_limit(kind: str, who: str, limit: int, window: int = RATE_WINDOW_SECONDS) -> bool:
    """Counts one more and says whether that is still allowed. The counter and
    its expiry are set together, so none can be left counting for ever."""
    counter = admin_protocol.rate_key(redis_store.instance(), kind, who)
    async with redis_store.redis().pipeline(transaction=True) as pipe:
        pipe.set(counter, 0, ex=window, nx=True)
        pipe.incr(counter)
        _, count = await pipe.execute()
    return count <= limit


def _own_counter(request: Request) -> str | None:
    """What a visitor with a limit of their own is counted as, or None."""
    if not config.current().trusted_proxies:
        return None
    address = _address(client_ip(request))
    if address is None or not address.is_global or _trusted(address):
        return None
    if address.version == 6:
        return str(ipaddress.IPv6Network((int(address) >> 64 << 64, 64)))
    return str(address)


async def sign_in_allowed(request: Request, kind: str) -> bool:
    """The limit on /login (kind "login") and on a callback whose state checked
    out ("callback"): see the module's docstring."""
    who = _own_counter(request)
    if who is None:
        return await within_limit(kind, "all", RATE_OVERALL)
    return await within_limit(kind, who, RATE_PER_ADDRESS)


def _pause_key() -> str:
    return redis_store.key("token-pause")


async def token_request_allowed() -> bool:
    """Asked just before a code is swapped for a token: not during a pause, and
    within the cap. A paused attempt is not counted."""
    if await redis_store.redis().get(_pause_key()) is not None:
        return False
    return await within_limit("token", "all", RATE_TOKENS)


async def pause_token_requests(seconds: int) -> None:
    """No worker asks for a token until then. A longer pause stays: each of
    the two commands is atomic (EXPIRE ... GT only ever lengthens), so two
    429s at once cannot leave the shorter one."""
    if not await redis_store.redis().set(_pause_key(), "1", ex=seconds, nx=True):
        await redis_store.redis().expire(_pause_key(), seconds, gt=True)


def _retry_after(reply: httpx2.Response) -> int:
    """How long a 429 asks to wait, from the header or else the body, as whole
    seconds from 1 to PAUSE_MAX_SECONDS."""
    values = [reply.headers.get("retry-after")]
    try:
        body = reply.json().get("retry_after")
    except (ValueError, AttributeError, RecursionError):  # not JSON, or not an object
        body = None
    if type(body) in (int, float):
        values.append(body)
    for value in values:
        try:
            seconds = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(seconds):
            return max(1, math.ceil(min(seconds, PAUSE_MAX_SECONDS)))
    return PAUSE_DEFAULT_SECONDS


async def _expect_ok(reply: httpx2.Response, what: str, *, pause: bool = False) -> None:
    """`pause` is for the token endpoint only: a 429 from the user endpoint
    belongs to one visitor's token, so it must not stop everyone else."""
    if reply.status_code == 429:
        if not pause:
            raise DiscordBusy(f"the {what} request answered 429")
        seconds = _retry_after(reply)
        await pause_token_requests(seconds)
        raise DiscordBusy(f"the {what} request answered 429; no token requests for {seconds} s")
    if reply.status_code != 200:
        raise DiscordError(f"the {what} request answered {reply.status_code}")


# --- the Discord sign-in ------------------------------------------------------------
def safe_next(value: str | None) -> str:
    """`value` when it is a path on this dashboard, else "/". Browsers read a
    backslash as a slash and drop tabs and newlines, so anything but plain
    printable ASCII is refused."""
    if (not value or len(value) > NEXT_MAX or not value.startswith("/") or value.startswith("//")
            or "\\" in value or not all("!" <= char <= "~" for char in value)):
        return "/"
    parts = urlsplit(value)
    return "/" if parts.scheme or parts.netloc else value


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


async def start_login(next_path: str) -> tuple[str, str]:
    """(state, Discord's address to send the browser to)."""
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    await redis_store.redis().set(admin_protocol.state_key(redis_store.instance(), state),
                                  json.dumps({"verifier": verifier, "next": safe_next(next_path)}),
                                  ex=STATE_TTL_SECONDS)
    settings = config.current()
    query = urlencode({"response_type": "code", "client_id": settings.client_id, "scope": "identify",
                       "redirect_uri": settings.redirect_uri, "state": state,
                       "code_challenge": _challenge(verifier), "code_challenge_method": "S256"})
    return state, f"{AUTHORIZE_URL}?{query}"


async def take_state(state: str, cookie: str) -> dict | None:
    """What start_login stored for `state`, once. None for a state that is
    unknown, used, expired or started in another browser."""
    if not _TOKEN_RE.fullmatch(state) or not hmac.compare_digest(state.encode(), cookie.encode()):
        return None
    return admin_protocol.load(await redis_store.redis().getdel(
        admin_protocol.state_key(redis_store.instance(), state)))


async def discord_user(code: str, verifier: str, http: httpx2.AsyncClient | None = None) -> User:
    """Swaps the code for a token, asks who the user is and forgets the token."""
    settings = config.current()
    client = http or httpx2.AsyncClient(timeout=10)
    # Discord asks API callers to name themselves in this shape.
    headers = {"User-Agent": "DiscordBot (admin-dashboard, 1.0)"}
    try:
        reply = await client.post(TOKEN_URL, headers=headers,
                                  auth=(settings.client_id, settings.client_secret),
                                  data={"grant_type": "authorization_code", "code": code,
                                        "redirect_uri": settings.redirect_uri, "code_verifier": verifier})
        await _expect_ok(reply, "token", pause=True)
        token = reply.json()["access_token"]
        reply = await client.get(ME_URL, headers={**headers, "Authorization": f"Bearer {token}"})
        await _expect_ok(reply, "user")
        data = reply.json()
        user_id = str(data["id"])
        if not _ID_RE.fullmatch(user_id):
            raise DiscordError("the user has no id")
        avatar = str(data.get("avatar") or "")
        return User(user_id, str(data.get("global_name") or data.get("username") or user_id)[:100],
                    AVATAR_URL.format(id=user_id, hash=avatar) if _AVATAR_RE.fullmatch(avatar) else "")
    except (httpx2.HTTPError, KeyError, TypeError, ValueError, AttributeError) as exc:
        # Only the type: a message can quote the reply, which may hold a token.
        raise DiscordError(type(exc).__name__) from None
    finally:
        if http is None:
            await client.aclose()
