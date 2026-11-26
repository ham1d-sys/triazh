from dataclasses import dataclass

from triazh.validate import TicketValidator

TICKET_FIELDNAMES = ("ticket_id", "sender", "subject", "body", "received_at")
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True)
class Schema:
    fieldnames: tuple[str, ...]
    timestamp_format: str


SCHEMA = Schema(fieldnames=TICKET_FIELDNAMES, timestamp_format=TIMESTAMP_FORMAT)


def make_ticket(**overrides: str) -> dict[str, str]:
    base = {
        "ticket_id": "T01",
        "sender": "maria.k@example.com",
        "subject": "Can't log in",
        "body": "I get invalid credentials every time I try.",
        "received_at": "2026-08-19 07:12:00",
    }
    return {**base, **overrides}


def run_all_checks(tickets: list[dict[str, str]]) -> TicketValidator:
    validator = TicketValidator(tickets, SCHEMA)
    validator.check_expected_fields_present_and_non_empty()
    validator.check_ticket_unique()
    validator.check_body_in_valid_tickets_gte_3_chars()
    validator.check_valid_received_at_timestamp()
    validator.check_valid_sender()
    validator.cleanup_tickets()
    return validator


def test_valid_ticket_passes_all_checks():
    ticket = make_ticket()
    validator = run_all_checks([ticket])
    assert validator.tickets == [ticket]
    assert validator.invalid_tickets == {}


def test_missing_field_marks_ticket_invalid():
    ticket = make_ticket()
    del ticket["body"]
    validator = run_all_checks([ticket])
    assert validator.tickets == []
    assert len(validator.invalid_tickets) == 1
    invalid = next(iter(validator.invalid_tickets.values()))
    assert invalid["reason"] == "Missing expected field(s)."


def test_empty_field_marks_ticket_invalid():
    ticket = make_ticket(subject="")
    validator = run_all_checks([ticket])
    assert validator.tickets == []
    invalid = next(iter(validator.invalid_tickets.values()))
    assert invalid["reason"] == "Empty expected field(s)."


def test_duplicate_ticket_marks_second_invalid():
    first = make_ticket()
    duplicate = make_ticket()
    different_body = make_ticket(body="Different content with same ticket_id.")
    validator = run_all_checks([first, duplicate, different_body])
    assert validator.tickets == [first, different_body]
    invalid = next(iter(validator.invalid_tickets.values()))
    assert "Duplicate of an earlier ticket" in invalid["reason"]


def test_short_body_marks_ticket_invalid():
    ticket = make_ticket(body="  ok  ")
    validator = run_all_checks([ticket])
    assert validator.tickets == []
    invalid = next(iter(validator.invalid_tickets.values()))
    assert invalid["reason"] == "`body` field is under 3 characters."


def test_invalid_timestamp_marks_ticket_invalid():
    ticket = make_ticket(received_at="2026/08/19 07:12:00")
    validator = run_all_checks([ticket])
    assert validator.tickets == []
    invalid = next(iter(validator.invalid_tickets.values()))
    assert invalid["reason"] == "`received_at` field contains an invalid timestamp."


def test_invalid_sender_marks_ticket_invalid():
    ticket = make_ticket(sender="not-an-email")
    validator = run_all_checks([ticket])
    assert validator.tickets == []
    invalid = next(iter(validator.invalid_tickets.values()))
    assert "`sender` field is not a valid email address" in invalid["reason"]


def test_multiple_check_failures_append_reasons():
    ticket = make_ticket(body="hi", sender="bad-email")
    validator = run_all_checks([ticket])
    assert validator.tickets == []
    invalid = next(iter(validator.invalid_tickets.values()))
    assert "`body` field is under 3 characters." in invalid["reason"]
    assert "`sender` field is not a valid email address" in invalid["reason"]
    assert "; " in invalid["reason"]
