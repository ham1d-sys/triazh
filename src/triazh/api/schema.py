from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class TicketSchema(BaseModel):
    """Define incoming ticket schema"""

    ticket_id: str
    sender: str
    subject: str
    body: str
    received_at: datetime

    @field_validator("received_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        """Require an explicit timezone or offset on timestamps."""
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(
                "received_at must include an explicit timezone or offset"
            )
        return value


class TriageSchema(BaseModel):
    """Define JSON output schema"""

    category: Literal["billing", "bug", "feature_request", "spam", "other"]
    urgency: Literal["low", "medium", "high"]


class EventSchema(BaseModel):
    """Event Schema"""

    event_id: str
    event_type: str
    tickets: list[TicketSchema] = Field(min_length=1)


class BatchAcceptedResponse(BaseModel):
    """Response returned when a ticket batch is accepted."""

    batch_id: str


class BatchInfoResponse(BaseModel):
    """Response returned for a batch status lookup."""

    batch_id: str
    idempotency_key: str | None = None
    status: str
    started_at: str
    finished_at: str | None = None
    prompt_sha256: str
    git_sha: str
    release: str | None = None
    config_json: str
    counts_json: str
    error: str | None = None
