from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel


@dataclass(frozen=True)
class TicketSchema:
    fieldnames: tuple[str, ...]
    timestamp_format: str


class TriageSchema(BaseModel):
    """Define JSON output schema"""

    category: Literal["billing", "bug", "feature_request", "spam", "other"]
    urgency: Literal["low", "medium", "high"]
    model_reason: str
