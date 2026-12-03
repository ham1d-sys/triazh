from dataclasses import dataclass


@dataclass(frozen=True)
class TicketSchema:
    fieldnames: tuple[str, ...]
    timestamp_format: str
