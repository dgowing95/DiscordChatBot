"""One module per page group. Each exports `router`, and app.py includes the
ones listed here."""
from dashboard.views import blocked, global_settings, overview, requests_page, running, schedules, servers
from dashboard.views import audit_log, memories, skills, usage_page, workflow_page, workspace_page

ROUTERS = (overview.router, servers.router, running.router, global_settings.router, blocked.router,
           requests_page.router, schedules.router, workflow_page.router, workspace_page.router,
           skills.router, memories.router, audit_log.router, usage_page.router)
