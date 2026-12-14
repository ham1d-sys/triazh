import hashlib
import json


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


TicketKey = tuple[str | None, str]


def ticket_key(
    ticket: dict[str, str],
    fieldnames: tuple[str, ...]
) -> TicketKey:
    """Identify a ticket by its id plus a hash of its other fields."""
    content = [ticket.get(name) for name in fieldnames if name != "ticket_id"]
    return ticket.get("ticket_id"), sha256_text(json.dumps(content))
