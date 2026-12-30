"""The admin dashboard (docs/admin-plan.md): a web service of its own, in its
own pod and image. It talks only to Redis and, at login, to Discord's OAuth
endpoints. It holds no bot token, no Docker socket and no LLM key."""
