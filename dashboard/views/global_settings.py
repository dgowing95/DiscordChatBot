"""The Global settings page. Not built yet."""
from fastapi import APIRouter, Depends, Request

from dashboard.app import render
from dashboard.auth import User, require

router = APIRouter()


@router.get("/settings")
async def global_settings(request: Request, user: User = Depends(require("settings.read"))):
    return render(request, "placeholder.html", title="Global settings")
