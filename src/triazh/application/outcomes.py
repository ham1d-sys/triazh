from typing import Any

from triazh.application.hashing import ticket_key
from triazh.application.manifest import DeliveryStatus
from triazh.application.triage import TriageProcessor
from triazh.application.validate import TICKET_FIELDNAMES


def _outcome_row(
    ticket: dict[str, Any],
    ticket_status: str,
    delivery_status: DeliveryStatus,
    *,
    include_triage: bool = False,
    include_reason: bool = False,
) -> dict[str, Any]:
    """Build one ticket outcome row dictionary."""
    row: dict[str, Any] = {
        "ticket_id": ticket["ticket_id"],
        "content_hash": ticket_key(ticket, TICKET_FIELDNAMES)[1],
        "ticket_status": ticket_status,
        "delivery_status": delivery_status.value,
    }
    if include_triage:
        row["category"] = ticket.get("category")
        row["urgency"] = ticket.get("urgency")
    if include_reason:
        row["review_reason"] = ticket.get("reason")
    return row


def build_outcome_rows(
    invalid_tickets: list[dict[str, Any]],
    pending_write_tickets: list[dict[str, Any]],
    processor: TriageProcessor,
) -> list[dict[str, Any]]:
    """Convert all batch ticket outcomes into database row dictionaries."""
    groups = (
        (
            [*processor.triaged, *pending_write_tickets],
            "triaged",
            DeliveryStatus.PENDING,
            True,
            False,
        ),
        (
            processor.needs_review,
            "needs_review",
            DeliveryStatus.PENDING,
            False,
            True,
        ),
        (
            processor.not_triaged,
            "not_triaged",
            DeliveryStatus.SKIPPED,
            False,
            True,
        ),
        (processor.skipped, "skipped", DeliveryStatus.SKIPPED, False, False),
        (invalid_tickets, "invalid", DeliveryStatus.SKIPPED, False, True),
    )
    return [
        _outcome_row(
            ticket,
            status,
            delivery_status,
            include_triage=with_triage,
            include_reason=with_reason,
        )
        for tickets, status, delivery_status, with_triage, with_reason in (
            groups
        )
        for ticket in tickets
    ]
