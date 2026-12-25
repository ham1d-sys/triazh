import logging
from datetime import datetime

import pytest
from pydantic import ValidationError

from triazh.api.schema import TicketSchema
from triazh.application.validate import validate_ticket, validate_tickets


def make_ticket(**overrides: str | datetime) -> TicketSchema:
    base: dict[str, str | datetime] = {
        "ticket_id": "T01",
        "sender": "maria.k@example.com",
        "subject": "Can't log in",
        "body": "I get invalid credentials every time I try.",
        "received_at": "2026-08-19T07:12:00Z",
    }
    return TicketSchema(**{**base, **overrides})  # type: ignore[arg-type]


def test_valid_ticket_passes_all_checks():
    ticket = make_ticket()
    valid, invalid = validate_tickets([ticket])
    assert valid == [ticket]
    assert invalid == []


def test_empty_field_marks_ticket_invalid():
    ticket = make_ticket(subject="")
    valid, invalid = validate_tickets([ticket])
    assert valid == []
    assert len(invalid) == 1
    assert invalid[0]["reason"] == "Empty expected field(s)."
    assert invalid[0]["received_at"] == "2026-08-19T07:12:00Z"


def test_naive_received_at_is_rejected():
    with pytest.raises(ValidationError, match="timezone"):
        make_ticket(received_at="2026-08-19 07:12:00")


def test_duplicate_ticket_marks_second_invalid():
    first = make_ticket()
    duplicate = make_ticket()
    different_body = make_ticket(body="Different content with same ticket_id.")
    valid, invalid = validate_tickets([first, duplicate, different_body])
    assert valid == [first, different_body]
    assert len(invalid) == 1
    assert "Duplicate of an earlier ticket" in invalid[0]["reason"]


def test_short_body_marks_ticket_invalid():
    ticket = make_ticket(body="  ok  ")
    valid, invalid = validate_tickets([ticket])
    assert valid == []
    assert len(invalid) == 1
    assert invalid[0]["reason"] == "`body` field is under 3 characters."


def test_invalid_sender_marks_ticket_invalid():
    ticket = make_ticket(sender="not-an-email")
    valid, invalid = validate_tickets([ticket])
    assert valid == []
    assert len(invalid) == 1
    assert (
        "`sender` field is not a valid email address" in invalid[0]["reason"]
    )


def test_multiple_check_failures_append_reasons():
    ticket = make_ticket(body="hi", sender="bad-email")
    valid, invalid = validate_tickets([ticket])
    assert valid == []
    assert len(invalid) == 1
    assert "`body` field is under 3 characters." in invalid[0]["reason"]
    assert (
        "`sender` field is not a valid email address" in invalid[0]["reason"]
    )
    assert "; " in invalid[0]["reason"]


def test_validate_ticket_valid():
    assert validate_ticket(make_ticket()) is None


def test_validate_ticket_empty_field_gates_other_checks():
    empty_ticket = make_ticket(subject="", body="hi", sender="bad-email")
    assert validate_ticket(empty_ticket) == "Empty expected field(s)."


def test_validate_ticket_multiple_reasons_joined():
    ticket = make_ticket(body="hi", sender="bad-email")
    reason = validate_ticket(ticket)
    assert reason is not None
    parts = reason.split("; ")
    assert len(parts) == 2
    assert parts[0] == "`body` field is under 3 characters."
    assert parts[1].startswith("`sender` field is not a valid email address")


def test_duplicates_skip_gate_failed_and_preserve_order_on_post_gate_invalid():
    gate_failed_1 = make_ticket(subject="")
    gate_failed_2 = make_ticket(subject="")
    post_gate_1 = make_ticket(body="hi")
    post_gate_2 = make_ticket(body="hi")

    valid, invalid = validate_tickets(
        [gate_failed_1, gate_failed_2, post_gate_1, post_gate_2]
    )
    assert valid == []
    assert len(invalid) == 4
    assert invalid[0]["reason"] == "Empty expected field(s)."
    assert invalid[1]["reason"] == "Empty expected field(s)."
    assert invalid[2]["reason"] == "`body` field is under 3 characters."
    assert invalid[3]["reason"] == (
        "Duplicate of an earlier ticket (same `ticket_id` and content).; `body` field is under 3 characters."
    )


def test_validate_tickets_logs_tallied_warnings(caplog):
    empty = make_ticket(subject="")
    short_body = make_ticket(body="hi")
    bad_sender = make_ticket(sender="bad-email")
    first = make_ticket()
    dup = make_ticket()

    with caplog.at_level(
        logging.WARNING, logger="triazh.application.validate"
    ):
        validate_tickets([empty, short_body, bad_sender, first, dup])

    messages = [record.message for record in caplog.records]
    assert "Found 1 tickets with empty field(s)." in messages
    assert (
        "Found 1 ticket(s) whose `body` field is under 3 characters."
        in messages
    )
    assert (
        "Found 1 ticket(s) whose `sender` field doesn't match an email address' format."
        in messages
    )
    assert (
        "Found 1 duplicate ticket(s) (same `ticket_id` and content)."
        in messages
    )
