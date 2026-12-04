import logging
from collections import Counter
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from email_validator import EmailNotValidError, validate_email

from triazh.formatting import strptime_format_to_iso_8601_template
from triazh.hashing import TicketKey, ticket_key
from triazh.schema import TicketSchema

logger = logging.getLogger(__name__)

_MISSING_FIELDS_REASON = "Missing expected field(s)."
_EMPTY_FIELDS_REASON = "Empty expected field(s)."
_SHORT_BODY_REASON = "`body` field is under 3 characters."
_INVALID_TIMESTAMP_REASON = "`received_at` field contains an invalid timestamp."
_INVALID_SENDER_PREFIX = "`sender` field is not a valid email address"
_DUPLICATE_REASON = "Duplicate of an earlier ticket (same `ticket_id` and content)."


def _check_expected_fields(ticket: Mapping[str, Any], fieldnames: tuple[str, ...]) -> str | None:
    """Ensure all expected ticket fields are present and non-empty."""
    actual_fields = set(ticket.keys())
    if set(fieldnames) - actual_fields:
        return _MISSING_FIELDS_REASON

    if any(not ticket.get(field) for field in fieldnames):
        return _EMPTY_FIELDS_REASON

    return None


def _check_body_length(ticket: Mapping[str, Any]) -> str | None:
    """Ensure the ticket body has at least 3 non-whitespace characters."""
    raw_body = ticket.get("body")
    body = raw_body.strip() if isinstance(raw_body, str) else ""
    if len(body) < 3:
        return _SHORT_BODY_REASON
    return None


def _check_received_at(ticket: Mapping[str, Any], timestamp_format: str) -> str | None:
    """Ensure the received_at field matches the expected timestamp format."""
    received_at = ticket.get("received_at")
    if not isinstance(received_at, str):
        return _INVALID_TIMESTAMP_REASON
    try:
        datetime.strptime(received_at, timestamp_format)
    except ValueError:
        return _INVALID_TIMESTAMP_REASON
    return None


def _check_sender(ticket: Mapping[str, Any]) -> str | None:
    """Ensure the sender field is a valid email address (RFC syntax, no DNS lookup)."""
    raw_sender = ticket.get("sender")
    sender = raw_sender if isinstance(raw_sender, str) else ""
    try:
        validate_email(
            sender,
            check_deliverability=False,
            allow_quoted_local=True,
            allow_domain_literal=True,
        )
    except EmailNotValidError as error:
        return f"{_INVALID_SENDER_PREFIX} ({error})"
    return None


def _build_invalid_ticket(
    ticket: Mapping[str, Any],
    fieldnames: tuple[str, ...],
    reason: str,
) -> dict[str, Any]:
    """Build an invalid ticket record containing only schema fields and the failure reason."""
    return {
        **{name: ticket.get(name) for name in fieldnames},
        "reason": reason,
    }


def _find_duplicates(tickets: list[dict[str, str]], fieldnames: tuple[str, ...]) -> list[bool]:
    """Identify duplicate tickets among those passing the expected-fields gate (first one wins)."""
    seen: set[TicketKey] = set()
    duplicate_flags: list[bool] = []
    for ticket in tickets:
        if _check_expected_fields(ticket, fieldnames) is not None:
            duplicate_flags.append(False)
            continue
        key = ticket_key(ticket, fieldnames)
        is_duplicate = key in seen
        seen.add(key)
        duplicate_flags.append(is_duplicate)
    return duplicate_flags


def _log_validation_warnings(invalid_tickets: list[dict[str, Any]], timestamp_format: str) -> None:
    """Tally failure reasons across invalid tickets and emit one warning per failure category."""
    counts: Counter[str] = Counter()
    for ticket in invalid_tickets:
        for reason in ticket["reason"].split("; "):
            if reason.startswith(_INVALID_SENDER_PREFIX):
                counts[_INVALID_SENDER_PREFIX] += 1
            else:
                counts[reason] += 1

    if counts[_EMPTY_FIELDS_REASON]:
        logger.warning(f"Found {counts[_EMPTY_FIELDS_REASON]} tickets with empty field(s).")
    if counts[_MISSING_FIELDS_REASON]:
        logger.warning(f"Found {counts[_MISSING_FIELDS_REASON]} tickets with missing field(s).")
    if counts[_SHORT_BODY_REASON]:
        logger.warning(f"Found {counts[_SHORT_BODY_REASON]} ticket(s) whose `body` field is under 3 characters.")
    if counts[_INVALID_TIMESTAMP_REASON]:
        readable_timestamp_format = strptime_format_to_iso_8601_template(timestamp_format)
        logger.warning(
            f"Found {counts[_INVALID_TIMESTAMP_REASON]} ticket(s) whose `received_at` timestamp field "
            f"does not follow the expected '{readable_timestamp_format}' format."
        )
    if counts[_INVALID_SENDER_PREFIX]:
        logger.warning(
            f"Found {counts[_INVALID_SENDER_PREFIX]} ticket(s) whose `sender` field "
            "doesn't match an email address' format."
        )
    if counts[_DUPLICATE_REASON]:
        logger.warning(f"Found {counts[_DUPLICATE_REASON]} duplicate ticket(s) (same `ticket_id` and content).")


def validate_ticket(ticket: Mapping[str, Any], ticket_schema: TicketSchema) -> str | None:
    """Validate a single ticket, returning a failure reason string or None if valid."""
    gate_reason = _check_expected_fields(ticket, ticket_schema.fieldnames)
    if gate_reason is not None:
        return gate_reason

    reasons = [
        reason
        for reason in (
            _check_body_length(ticket),
            _check_received_at(ticket, ticket_schema.timestamp_format),
            _check_sender(ticket),
        )
        if reason is not None
    ]
    return "; ".join(reasons) if reasons else None


def validate_tickets(
    tickets: list[dict[str, str]],
    ticket_schema: TicketSchema,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Validate a batch of tickets, returning (valid_tickets, invalid_tickets)."""
    duplicate_flags = _find_duplicates(tickets, ticket_schema.fieldnames)

    valid_tickets: list[dict[str, str]] = []
    invalid_tickets: list[dict[str, Any]] = []

    for ticket, is_duplicate in zip(tickets, duplicate_flags, strict=True):
        reasons: list[str] = []
        if is_duplicate:
            reasons.append(_DUPLICATE_REASON)

        per_ticket_reason = validate_ticket(ticket, ticket_schema)
        if per_ticket_reason is not None:
            reasons.append(per_ticket_reason)

        if reasons:
            invalid_tickets.append(_build_invalid_ticket(ticket, ticket_schema.fieldnames, "; ".join(reasons)))
        else:
            valid_tickets.append(ticket)

    _log_validation_warnings(invalid_tickets, ticket_schema.timestamp_format)
    return valid_tickets, invalid_tickets
