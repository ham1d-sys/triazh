import logging
from collections import Counter
from datetime import UTC
from typing import Any

from email_validator import EmailNotValidError, validate_email

from triazh.api.schema import TicketSchema
from triazh.application.hashing import TicketKey, ticket_key

logger = logging.getLogger(__name__)

TICKET_FIELDNAMES: tuple[str, ...] = tuple(TicketSchema.model_fields)
_TICKET_FIELDNAMES = TICKET_FIELDNAMES

_EMPTY_FIELDS_REASON = "Empty expected field(s)."
_SHORT_BODY_REASON = "`body` field is under 3 characters."
_INVALID_SENDER_PREFIX = "`sender` field is not a valid email address"
_DUPLICATE_REASON = (
    "Duplicate of an earlier ticket (same `ticket_id` and content)."
)


def ticket_to_dict(ticket: TicketSchema) -> dict[str, str]:
    """Convert a TicketSchema into a string dictionary formatted for hashing and reporting."""
    return {
        "ticket_id": ticket.ticket_id,
        "sender": ticket.sender,
        "subject": ticket.subject,
        "body": ticket.body,
        "received_at": ticket.received_at.astimezone(UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
    }


def _check_empty_fields(ticket: TicketSchema) -> str | None:
    """Ensure all expected ticket fields are non-empty."""
    if any(not getattr(ticket, field) for field in _TICKET_FIELDNAMES):
        return _EMPTY_FIELDS_REASON
    return None


def _check_body_length(ticket: TicketSchema) -> str | None:
    """Ensure the ticket body has at least 3 non-whitespace characters."""
    if len(ticket.body.strip()) < 3:
        return _SHORT_BODY_REASON
    return None


def _check_sender(ticket: TicketSchema) -> str | None:
    """Ensure the sender field is a valid email address (RFC syntax, no DNS lookup)."""
    try:
        validate_email(
            ticket.sender,
            check_deliverability=False,
            allow_quoted_local=True,
            allow_domain_literal=True,
        )
    except EmailNotValidError as error:
        return f"{_INVALID_SENDER_PREFIX} ({error})"
    return None


def _build_invalid_ticket(ticket: TicketSchema, reason: str) -> dict[str, Any]:
    """Build an invalid ticket record containing only schema fields and the failure reason."""
    return {
        **ticket_to_dict(ticket),
        "reason": reason,
    }


def _find_duplicates(tickets: list[TicketSchema]) -> list[bool]:
    """Identify duplicate tickets among those passing the empty-fields gate (first one wins)."""
    seen: set[TicketKey] = set()
    duplicate_flags: list[bool] = []
    for ticket in tickets:
        if _check_empty_fields(ticket) is not None:
            duplicate_flags.append(False)
            continue
        key = ticket_key(ticket_to_dict(ticket), _TICKET_FIELDNAMES)
        is_duplicate = key in seen
        seen.add(key)
        duplicate_flags.append(is_duplicate)
    return duplicate_flags


def _log_validation_warnings(invalid_tickets: list[dict[str, Any]]) -> None:
    """Tally failure reasons across invalid tickets and emit one warning per failure category."""
    counts: Counter[str] = Counter()
    for ticket in invalid_tickets:
        for reason in ticket["reason"].split("; "):
            if reason.startswith(_INVALID_SENDER_PREFIX):
                counts[_INVALID_SENDER_PREFIX] += 1
            else:
                counts[reason] += 1

    if counts[_EMPTY_FIELDS_REASON]:
        logger.warning(
            f"Found {counts[_EMPTY_FIELDS_REASON]} tickets with empty field(s)."
        )
    if counts[_SHORT_BODY_REASON]:
        logger.warning(
            f"Found {counts[_SHORT_BODY_REASON]} ticket(s) whose `body` field is under 3 characters."
        )
    if counts[_INVALID_SENDER_PREFIX]:
        logger.warning(
            f"Found {counts[_INVALID_SENDER_PREFIX]} ticket(s) whose `sender` field "
            "doesn't match an email address' format."
        )
    if counts[_DUPLICATE_REASON]:
        logger.warning(
            f"Found {counts[_DUPLICATE_REASON]} duplicate ticket(s) (same `ticket_id` and content)."
        )


def validate_ticket(ticket: TicketSchema) -> str | None:
    """Validate a single ticket, returning a failure reason string or None if valid."""
    gate_reason = _check_empty_fields(ticket)
    if gate_reason is not None:
        return gate_reason

    reasons = [
        reason
        for reason in (
            _check_body_length(ticket),
            _check_sender(ticket),
        )
        if reason is not None
    ]
    return "; ".join(reasons) if reasons else None


def validate_tickets(
    tickets: list[TicketSchema],
) -> tuple[list[TicketSchema], list[dict[str, Any]]]:
    """Validate a batch of tickets, returning (valid_tickets, invalid_tickets)."""
    duplicate_flags = _find_duplicates(tickets)

    valid_tickets: list[TicketSchema] = []
    invalid_tickets: list[dict[str, Any]] = []

    for ticket, is_duplicate in zip(tickets, duplicate_flags, strict=True):
        reasons: list[str] = []
        if is_duplicate:
            reasons.append(_DUPLICATE_REASON)

        per_ticket_reason = validate_ticket(ticket)
        if per_ticket_reason is not None:
            reasons.append(per_ticket_reason)

        if reasons:
            invalid_tickets.append(
                _build_invalid_ticket(ticket, "; ".join(reasons))
            )
        else:
            valid_tickets.append(ticket)

    _log_validation_warnings(invalid_tickets)
    return valid_tickets, invalid_tickets
