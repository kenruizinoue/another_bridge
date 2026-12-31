"""POST /trace: the app's events for the timeline (ticket 52). Phone key
only. See services/trace.py."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from config import ANOTHER_CODER_RATE_LIMIT_SESSIONS
from services import trace
from services.rate_limiter import limiter

router = APIRouter()


class TraceBatch(BaseModel):
    run: str = Field(max_length=40)  # one start of the app
    app: str = Field(max_length=20)  # its version
    sent_at: float  # the phone's clock, epoch seconds
    events: list[dict[str, Any]] = Field(max_length=500)


@router.post("/trace")
@limiter.limit(ANOTHER_CODER_RATE_LIMIT_SESSIONS)
def add_trace(request: Request, body: TraceBatch) -> dict[str, int]:
    return {"kept": trace.from_phone(body.run, body.app, body.sent_at, body.events)}
