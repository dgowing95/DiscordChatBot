"""The dashboard's web app: `uvicorn dashboard.app:app`.

`app` builds itself from the environment on first use, not at import, so tests
and the page modules can import this module with nothing set. A configuration
the dashboard must not start with fails uvicorn's startup.

One middleware (`Guard`) wraps every request: it sets the security headers,
caps the request body, checks `Origin`, the session and the CSRF token on
anything that changes something, and turns a crash into a plain error page. Page
code does none of this; it only says `Depends(require(...))` and calls
`render()`.

A signed-out change is refused in `Guard`, before anything is read: FastAPI reads
a route's declared Form, File or JSON body before `require()` runs. Signing out
is the one POST that works without a session.

No slash redirects: they would be built from the request's Host and scheme, and
the address comes only from the base URL.

For pages that use HTMX: an error answer is a small notice swapped into
`#flash` (base.html), so a failed action is never silent. htmx runs with eval
off (the CSP), so `hx-on`, `js:` values and trigger filters do not work.
"""
import hmac
import logging
import math
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.body_limit import RequestBodyLimitMiddleware

from classes import admin_protocol

from dashboard import audit, auth, config as config_module, redis_store
from dashboard.auth import User, require

log = logging.getLogger("dashboard.app")

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")

# (path, label) for the left menu. Later phases add their pages here.
MENU = (("/", "Overview"), ("/running", "Running work"), ("/servers", "Servers"),
        ("/settings", "Global settings"), ("/blocked", "Blocked users"), ("/requests", "Requests"),
        ("/schedules", "Schedules"),
        ("/audit", "Audit log"), ("/usage", "Usage"))

CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; "
       "img-src 'self' https://cdn.discordapp.com; connect-src 'self'; "
       "form-action 'self' https://discord.com; frame-ancestors 'none'; base-uri 'none'")

# The most one request may send. The largest real one is a settings import,
# whose own limit is 256 KB of text, up to three bytes a character in a form.
BODY_MAX = 2 * 1024 * 1024

ERRORS = {
    400: ("That request did not make sense", "Go back, reload the page and try again."),
    403: ("Not allowed", "This page is out of date or you may not do that. Reload it and try again."),
    404: ("Page not found", "There is nothing at this address."),
    405: ("That is not something this page does", "Go back and use the buttons on the page."),
    413: ("That is too large", "Send something smaller and try again."),
    429: ("Too many tries", "Wait a few minutes, then try again."),
    500: ("Something went wrong", "Try again. If it keeps happening, look at the dashboard's log."),
    502: ("Discord did not answer", "Try signing in again in a moment."),
}

_last_heard = None      # when this process last saw the bot's state


def render(request: Request, template: str, *, status_code: int = 200, headers: dict | None = None,
           **context):
    """A page or fragment, with what base.html needs: the user, the CSRF token,
    the bot's state and the menu."""
    session = getattr(request.state, "session", None)
    context = {
        "user": session.user if session else None,
        "csrf": session.csrf if session else "",
        "bot": getattr(request.state, "bot", None),
        "menu": MENU,
        "path": request.url.path,
        "version": config_module.current().version,
        **context,
    }
    return templates.TemplateResponse(request, template, context, status_code=status_code,
                                      headers=headers)


def error_page(request: Request, status: int, title: str = "", message: str = ""):
    """A plain page, or for HTMX a notice in #flash. Needs no Redis."""
    default_title, default_message = ERRORS.get(status, ERRORS[500 if status >= 500 else 400])
    context = {"title": title or default_title, "message": message or default_message}
    if request.headers.get("hx-request"):
        return render(request, "partials/flash.html", status_code=status,
                      headers={"HX-Retarget": "#flash", "HX-Reswap": "innerHTML"}, **context)
    # No menu or user: an error page stands on its own.
    return render(request, "error.html", status_code=status, user=None, csrf="", **context)


def _heartbeat(core: dict | None) -> float | None:
    """When the bot wrote `core`, or None for a value that does not say."""
    at = core.get("at") if core else None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    try:
        at = float(at)
    except OverflowError:  # a whole number of hundreds of digits
        return None
    return at if math.isfinite(at) else None


async def bot_state() -> dict:
    """What the top bar says about the bot. The `core` key expires 30 seconds
    after the bot stops writing it, so how long it has been silent is only
    known if this process saw it before."""
    global _last_heard
    core = await redis_store.get_json(redis_store.key(admin_protocol.CORE))
    now = redis_store.now()
    at = _heartbeat(core)
    if at is not None:
        _last_heard = at
        version = core.get("version")
        if not isinstance(version, str) or not version:
            version = "dev"
        return {"online": True, "version": version[:50], "ago": max(0, int(now - at))}
    minutes = None if _last_heard is None else max(0, int((now - _last_heard) // 60))
    lead = "The bot has not reported in."
    if minutes is not None:
        lead = ("The bot has not reported in for less than a minute." if minutes < 1 else
                f"The bot has not reported in for {minutes} minute{'' if minutes == 1 else 's'}.")
    return {"online": False, "text": f"{lead} Changes are saved and apply when it is back."}


async def _page_state(request: Request) -> None:
    """Fetches the bot's state for a signed-in page, so render() can stay
    synchronous."""
    if await auth.load_session(request) is not None:
        request.state.bot = await bot_state()


class Guard:
    """Security headers, the body cap, the session and CSRF check and the
    last-resort error page. Pure ASGI, so that it sees every answer, the error
    ones included."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        scope.setdefault("state", {})
        path = scope["path"]
        started = False

        async def guarded_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = CSP
                headers["X-Content-Type-Options"] = "nosniff"
                # Nothing for another site. Not "no-referrer": with that a
                # browser sends "Origin: null" with our own plain form posts.
                headers["Referrer-Policy"] = "same-origin"
                headers["X-Frame-Options"] = "DENY"
                if config_module.current().secure:
                    headers["Strict-Transport-Security"] = "max-age=31536000"
                if path != "/healthz" and not path.startswith("/static/"):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        async def checked(scope, receive, send):
            request = Request(scope, receive)
            try:
                if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
                    refusal, receive = await self._check(request, receive)
                    if refusal is not None:
                        return await refusal(scope, receive, send)
                await self.app(scope, receive, send)
            except StarletteHTTPException as exc:
                # From _check reading the form: past the cap, or not a form.
                if started:
                    raise
                await error_page(request, exc.status_code)(scope, receive, send)
            except Exception:
                log.exception("request failed: %s %s", scope["method"], path)
                if started:
                    raise
                await error_page(request, 500)(scope, receive, send)

        # A body that says it is too large is refused unread. One that does not
        # say (chunked) is stopped by the limit when it runs past.
        request = Request(scope, receive)
        length = request.headers.get("content-length", "")
        if length.isdecimal() and int(length) > BODY_MAX:
            return await error_page(request, 413)(scope, receive, guarded_send)
        await RequestBodyLimitMiddleware(checked, max_body_size=BODY_MAX)(scope, receive, guarded_send)

    async def _check(self, request: Request, receive):
        """For a request that changes something: (an answer that refuses it or
        None, the receive to go on with)."""
        if request.headers.get("origin") != config_module.current().origin:
            return error_page(request, 403), receive
        session = await auth.load_session(request)
        if session is None:
            if request.scope["path"] == "/logout":
                return None, receive
            return await _signed_out(request, auth.SignedOut()), receive
        token = request.headers.get("x-csrf-token")
        content_type = request.headers.get("content-type", "")
        if token is None and content_type.startswith(("application/x-www-form-urlencoded",
                                                      "multipart/form-data")):
            body = await request.body()
            form = await request.form()
            field = form.get("csrf")
            token = field if isinstance(field, str) else None
            await form.close()
            receive = _replay(body, receive)
        if not token or not _same(token, session.csrf):
            return error_page(request, 403), receive
        return None, receive


def _same(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode(), expected.encode())


def _replay(body: bytes, receive):
    """The body again, for the route that reads it after the CSRF check did."""
    done = False

    async def replay():
        nonlocal done
        if done:
            return await receive()
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replay


async def _signed_out(request: Request, exc: auth.SignedOut):
    htmx = request.headers.get("hx-request")
    if htmx:
        # Back to the page the person was on, not to the fragment's address.
        try:
            parts = urlsplit(request.headers.get("hx-current-url", ""))
            wanted = parts.path + (f"?{parts.query}" if parts.query else "")
        except ValueError:  # not an address at all
            wanted = "/"
    elif request.method in ("GET", "HEAD"):
        wanted = quote(request.url.path) + (f"?{request.url.query}" if request.url.query else "")
    else:
        wanted = "/"
    target = f"/login?next={quote(auth.safe_next(wanted), safe='/')}"
    if htmx:
        return HTMLResponse("", status_code=401, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


async def _http_error(request: Request, exc: StarletteHTTPException):
    return error_page(request, exc.status_code)


async def _bad_request(request: Request, exc: RequestValidationError):
    return error_page(request, 400)


# --- sign-in and the other routes of the app itself --------------------------------
async def _signed_in(request: Request, user: auth.User, next_path: str):
    """Starts the session, records it and sends the browser on."""
    old = await auth.load_session(request)
    if old is not None:
        await auth.delete_session(old.token)
    session = await auth.create_session(user)
    request.state.session = session
    await audit.record(request, "sign-in")
    settings = config_module.current()
    response = RedirectResponse(next_path, status_code=303)
    auth.set_cookie(response, settings.cookie_name, session.token, settings.max_seconds)
    auth.clear_cookie(response, settings.state_cookie_name)
    return response


async def login(request: Request, next: str = "/"):
    if not await auth.sign_in_allowed(request, "login"):
        return error_page(request, 429)
    settings = config_module.current()
    if settings.dev_login:
        # check() already refused a public base URL. This also refuses a request
        # that reached a local dashboard under another name (DNS rebinding).
        if request.url.hostname not in config_module.LOCAL_HOSTS:
            return error_page(request, 403)
        return await _signed_in(request, User(settings.dev_login, "Dev login", ""), auth.safe_next(next))
    state, url = await auth.start_login(next)
    response = RedirectResponse(url, status_code=303)
    auth.set_cookie(response, settings.state_cookie_name, state, auth.STATE_TTL_SECONDS)
    return response


async def callback(request: Request, code: str = "", state: str = ""):
    settings = config_module.current()
    stored = await auth.take_state(state, request.cookies.get(settings.state_cookie_name, ""))
    if stored is None or not code:
        return error_page(request, 400, "Sign-in did not finish",
                          "It took too long, was cancelled, or was already used. Start again.")
    if not await auth.sign_in_allowed(request, "callback"):
        return error_page(request, 429)
    if not await auth.token_request_allowed():
        return error_page(request, 429)
    try:
        user = await auth.discord_user(code, str(stored.get("verifier", "")), request.app.state.http)
    except auth.DiscordError as exc:
        log.warning("sign-in failed: %s", exc)
        return error_page(request, 429 if isinstance(exc, auth.DiscordBusy) else 502)
    if not await auth.within_limit("signin-id", user.id, auth.RATE_PER_ID):
        return error_page(request, 429)
    if user.id not in settings.admins:
        await audit.refused(request, user)
        return render(request, "refused.html", status_code=403, user=None, csrf="")
    return await _signed_in(request, user, auth.safe_next(stored.get("next")))


async def logout(request: Request):
    session = await auth.load_session(request)
    if session is not None:
        await auth.delete_session(session.token)
        await audit.record(request, "sign-out")
    response = render(request, "login.html", user=None, csrf="")
    auth.clear_cookie(response, config_module.current().cookie_name)
    return response


async def healthz():
    """For the pod's probes: it answers even when Redis does not."""
    return JSONResponse({"ok": True})


async def bot_state_fragment(request: Request, user: User = Depends(require("status.read", poll=True))):
    return render(request, "partials/bot_state.html")


class _HideCallbackQuery(logging.Filter):
    """uvicorn's access log prints the query string; the callback's holds the
    one-time code."""

    def filter(self, record):
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and str(args[2]).startswith("/auth/callback"):
            record.args = (*args[:2], "/auth/callback", *args[3:])
        return True


def create_app(config=None, redis=None, *, http=None, clock=None) -> FastAPI:
    """The app. `redis`, `http` (an httpx2.AsyncClient for Discord) and `clock`
    are for tests and local runs. Raises ConfigError."""
    global _last_heard
    settings = config or config_module.load()
    config_module.check(settings)
    if redis is None and not settings.redis_host:
        raise config_module.ConfigError("Set REDIS_HOST to the Redis the bot uses.")
    config_module.use(settings)
    redis_store.use(redis, clock)
    _last_heard = None
    # uvicorn sets up only its own loggers, so without this the audit lines
    # would go nowhere.
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("dashboard").setLevel(logging.INFO)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _HideCallbackQuery) for f in access.filters):
        access.addFilter(_HideCallbackQuery())

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.state.http = http
    app.add_middleware(Guard)
    app.add_exception_handler(auth.SignedOut, _signed_out)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(RequestValidationError, _bad_request)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    app.add_api_route("/healthz", healthz, methods=["GET", "HEAD"])
    app.add_api_route("/login", login, methods=["GET"])
    app.add_api_route("/auth/callback", callback, methods=["GET"])
    app.add_api_route("/logout", logout, methods=["POST"])
    app.add_api_route("/bot-state", bot_state_fragment, methods=["GET"],
                      dependencies=[Depends(_page_state)])

    # Imported here: the page modules import render() from this module.
    from dashboard.views import ROUTERS
    for router in ROUTERS:
        app.include_router(router, dependencies=[Depends(_page_state)])
    return app


class _FromEnvironment:
    """The app uvicorn runs, built on the first call. A bad configuration is
    reported as a failed startup; raised from here, uvicorn would take it for
    an app without a lifespan and serve errors instead of stopping."""

    def __init__(self):
        self._app = None

    async def __call__(self, scope, receive, send):
        if self._app is None:
            try:
                self._app = create_app()
            except config_module.ConfigError as exc:
                if scope["type"] != "lifespan":
                    raise
                log.error("The dashboard cannot start: %s", exc)
                await receive()
                await send({"type": "lifespan.startup.failed", "message": str(exc)})
                return
        await self._app(scope, receive, send)


app = _FromEnvironment()
