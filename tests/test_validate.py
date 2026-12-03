import logging
from dataclasses import dataclass

from triazh.validate import validate_ticket, validate_tickets

TICKET_FIELDNAMES = ("ticket_id", "sender", "subject", "body", "received_at")
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass(frozen=True)
class Schema:
    fieldnames: tuple[str, ...]
    timestamp_format: str


SCHEMA = Schema(fieldnames=TICKET_FIELDNAMES, timestamp_format=TIMESTAMP_FORMAT)


def make_ticket(**overrides: str | None) -> dict[str, str]:
    base: dict[str, str] = {
        "ticket_id": "T01",
        "sender": "maria.k@example.com",
        "subject": "Can't log in",
        "body": "I get invalid credentials every time I try.",
        "received_at": "2026-08-19 07:12:00",
    }
    return {**base, **overrides}  # type: ignore[dict-item]


def test_valid_ticket_passes_all_checks():
    ticket = make_ticket()
    valid, invalid = validate_tickets([ticket], SCHEMA)
    assert valid == [ticket]
    assert invalid == []


def test_missing_field_marks_ticket_invalid():
    ticket = make_ticket()
    del ticket["body"]
    valid, invalid = validate_tickets([ticket], SCHEMA)
    assert valid == []
    assert len(invalid) == 1
    assert invalid[0]["reason"] == "Missing expected field(s)."


def test_empty_field_marks_ticket_invalid():
    ticket = make_ticket(subject="")
    valid, invalid = validate_tickets([ticket], SCHEMA)
    assert valid == []
    assert len(invalid) == 1
    assert invalid[0]["reason"] == "Empty expected field(s)."


def test_duplicate_ticket_marks_second_invalid():
    first = make_ticket()
    duplicate = make_ticket()
    different_body = make_ticket(body="Different content with same ticket_id.")
    valid, invalid = validate_tickets([first, duplicate, different_body], SCHEMA)
    assert valid == [first, different_body]
    assert len(invalid) == 1
    assert "Duplicate of an earlier ticket" in invalid[0]["reason"]


def test_short_body_marks_ticket_invalid():
    ticket = make_ticket(body="  ok  ")
    valid, invalid = validate_tickets([ticket], SCHEMA)
    assert valid == []
    assert len(invalid) == 1
    assert invalid[0]["reason"] == "`body` field is under 3 characters."


def test_invalid_timestamp_marks_ticket_invalid():
    ticket = make_ticket(received_at="2026/08/19 07:12:00")
    valid, invalid = validate_tickets([ticket], SCHEMA)
    assert valid == []
    assert len(invalid) == 1
    assert invalid[0]["reason"] == "`received_at` field contains an invalid timestamp."


def test_invalid_sender_marks_ticket_invalid():
    ticket = make_ticket(sender="not-an-email")
    valid, invalid = validate_tickets([ticket], SCHEMA)
    assert valid == []
    assert len(invalid) == 1
    assert "`sender` field is not a valid email address" in invalid[0]["reason"]


def test_multiple_check_failures_append_reasons():
    ticket = make_ticket(body="hi", sender="bad-email")
    valid, invalid = validate_tickets([ticket], SCHEMA)
    assert valid == []
    assert len(invalid) == 1
    assert "`body` field is under 3 characters." in invalid[0]["reason"]
    assert "`sender` field is not a valid email address" in invalid[0]["reason"]
    assert "; " in invalid[0]["reason"]


def test_validate_ticket_valid():
    assert validate_ticket(make_ticket(), SCHEMA) is None


def test_validate_ticket_missing_field_gates_other_checks():
    ticket = make_ticket(body="hi", received_at="bad", sender="bad-email")
    del ticket["subject"]
    assert validate_ticket(ticket, SCHEMA) == "Missing expected field(s)."


def test_validate_ticket_empty_and_none_field_gates_other_checks():
    empty_ticket = make_ticket(subject="", body="hi", received_at="bad", sender="bad-email")
    assert validate_ticket(empty_ticket, SCHEMA) == "Empty expected field(s)."

    none_ticket = make_ticket(subject=None, body="hi", received_at="bad", sender="bad-email")
    assert validate_ticket(none_ticket, SCHEMA) == "Empty expected field(s)."


def test_validate_ticket_multiple_reasons_joined():
    ticket = make_ticket(body="hi", received_at="bad", sender="bad-email")
    reason = validate_ticket(ticket, SCHEMA)
    assert reason is not None
    parts = reason.split("; ")
    assert len(parts) == 3
    assert parts[0] == "`body` field is under 3 characters."
    assert parts[1] == "`received_at` field contains an invalid timestamp."
    assert parts[2].startswith("`sender` field is not a valid email address")


def test_duplicates_skip_gate_failed_and_preserve_order_on_post_gate_invalid():
    gate_failed_1 = make_ticket(subject="")
    gate_failed_2 = make_ticket(subject="")
    post_gate_1 = make_ticket(body="hi")
    post_gate_2 = make_ticket(body="hi")

    valid, invalid = validate_tickets([gate_failed_1, gate_failed_2, post_gate_1, post_gate_2], SCHEMA)
    assert valid == []
    assert len(invalid) == 4
    assert invalid[0]["reason"] == "Empty expected field(s)."
    assert invalid[1]["reason"] == "Empty expected field(s)."
    assert invalid[2]["reason"] == "`body` field is under 3 characters."
    assert invalid[3]["reason"] == (
        "Duplicate of an earlier ticket (same `ticket_id` and content).; `body` field is under 3 characters."
    )


def test_validate_tickets_logs_tallied_warnings(caplog):
    missing = make_ticket()
    del missing["body"]
    empty = make_ticket(subject="")
    short_and_bad_ts = make_ticket(body="hi", received_at="bad")
    bad_sender = make_ticket(sender="bad-email")
    first = make_ticket()
    dup = make_ticket()

    with caplog.at_level(logging.WARNING, logger="triazh.validate"):
        validate_tickets([missing, empty, short_and_bad_ts, bad_sender, first, dup], SCHEMA)

    messages = [record.message for record in caplog.records]
    assert "Found 1 tickets with empty field(s)." in messages
    assert "Found 1 tickets with missing field(s)." in messages
    assert "Found 1 ticket(s) whose `body` field is under 3 characters." in messages
    assert (
        "Found 1 ticket(s) whose `received_at` timestamp field "
        "does not follow the expected 'YYYY-MM-DD HH:MM:SS' format." in messages
    )
    assert "Found 1 ticket(s) whose `sender` field doesn't match an email address' format." in messages
    assert "Found 1 duplicate ticket(s) (same `ticket_id` and content)." in messages
