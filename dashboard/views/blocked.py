"""The Blocked users page. Not built yet."""
from fastapi import APIRouter, Depends, Request

from dashboard.app import render
from dashboard.auth import User, require

router = APIRouter()


@router.get("/blocked")
async def blocked(request: Request, user: User = Depends(require("blocked.read"))):
    return render(request, "placeholder.html", title="Blocked users")
