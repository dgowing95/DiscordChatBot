"""One module per page group. Each exports `router`, and app.py includes the
ones listed here."""
from dashboard.views import blocked, global_settings, overview, requests_page, running, schedules, servers
from dashboard.views import memories, skills

ROUTERS = (overview.router, servers.router, running.router, global_settings.router, blocked.router,
           requests_page.router, schedules.router, skills.router, memories.router)
