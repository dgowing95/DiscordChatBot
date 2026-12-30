"""The audit log's writing side (dashboard/audit.py).

Run from the repo root: pytest dashboard/tests/dashboard_audit_tests.py
"""
import asyncio
import json
import logging

from fastapi import APIRouter, Depends, Request

from dashboard import audit, auth
from dashboard.auth import require

AUDIT = "dcb:admin:v1:test:audit"


def _change(web):
    router = APIRouter()

    @router.post("/change")
    async def change(request: Request, user=Depends(require("settings.write"))):
        await audit.record(request, "setting.save", target="BRAIN_MAX_TURNS", old="100",
                           new="60\nfake line", guild="111111111111111111", detail="test")
        return {}

    web.include_router(router)


def test_an_entry_in_redis_and_in_the_log(web, client, fake_redis, clock, admin_id, caplog):
    _change(web)
    with caplog.at_level(logging.INFO, logger="dashboard.audit"):
        assert client.post("/change").status_code == 200
    [(_, entry)] = asyncio.run(fake_redis.xrange(AUDIT))
    assert entry == {"at": repr(clock.now), "by": admin_id, "name": "Test Admin", "ip": "testclient",
                     "action": "setting.save", "guild": "111111111111111111",
                     "target": "BRAIN_MAX_TURNS", "old": "100", "new": "60\nfake line", "detail": "test"}
    [line] = [r.getMessage() for r in caplog.records if r.name == "dashboard.audit"]
    assert "\n" not in line and json.loads(line.removeprefix("audit ")) == entry
    assert client.cookies["__Host-dcb_session"] not in line


def test_the_log_keeps_the_line_when_redis_refuses_it(web, client, fake_redis, monkeypatch, caplog):
    _change(web)

    async def down(*args, **kwargs):
        raise ConnectionError("Redis is down")
    monkeypatch.setattr(fake_redis, "xadd", down)
    with caplog.at_level(logging.INFO, logger="dashboard.audit"):
        assert client.post("/change").status_code == 500
    assert any("setting.save" in r.getMessage() for r in caplog.records)


def test_the_refused_list_is_short(web, fake_redis, monkeypatch):
    monkeypatch.setattr(audit.admin_protocol, "REFUSED_MAX", 2)

    class Visitor:
        client = None

    async def refuse():
        for n in range(4):
            await audit.refused(Visitor(), auth.User(f"11111111111111111{n}", f"n{n}", ""))

    asyncio.run(refuse())
    items = [json.loads(i) for i in fake_redis.data["dcb:admin:v1:test:refused"]]
    assert [i["name"] for i in items] == ["n3", "n2"]
    assert AUDIT not in fake_redis.data
