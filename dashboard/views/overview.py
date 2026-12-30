"""The Overview page. Not built yet."""
from fastapi import APIRouter, Depends, Request

from dashboard.app import render
from dashboard.auth import User, require

router = APIRouter()


@router.get("/")
async def overview(request: Request, user: User = Depends(require("overview.read"))):
    return render(request, "placeholder.html", title="Overview")
