"""One module per page group. Each exports `router`, and app.py includes the
ones listed here."""
from dashboard.views import blocked, global_settings, overview

ROUTERS = (overview.router, global_settings.router, blocked.router)
