import hashlib
from pathlib import Path

import pytest

from triazh.hashing import sha256_file, sha256_text, ticket_key

FIELDNAMES = ("ticket_id", "sender", "subject", "body", "received_at")


def test_sha256_text_matches_hashlib():
    expected = hashlib.sha256(b"hello world").hexdigest()
    assert sha256_text("hello world") == expected
    assert sha256_text("hello world") != sha256_text("hello world!")


def test_sha256_file_matches_content_digest(tmp_path: Path):
    file_path = tmp_path / "sample.txt"
    file_path.write_text("line1\nline2\n", encoding="utf-8")
    assert sha256_file(file_path) == sha256_text("line1\nline2\n")


def test_sha256_file_missing_raises_file_not_found(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        sha256_file(tmp_path / "does_not_exist.txt")


def test_ticket_key_identifies_id_and_content_and_ignores_extra_fields():
    ticket = {
        "ticket_id": "T01",
        "sender": "a@example.com",
        "subject": "Help",
        "body": "Broken",
        "received_at": "2026-08-19 07:12:00",
    }
    key1 = ticket_key(ticket, FIELDNAMES)
    key2 = ticket_key({**ticket, "category": "bug"}, FIELDNAMES)
    key_changed_body = ticket_key({**ticket, "body": "Fixed"}, FIELDNAMES)

    assert key1[0] == "T01"
    assert key1 == key2
    assert key1 != key_changed_body


def test_ticket_key_missing_ticket_id_returns_none_id():
    key = ticket_key({"sender": "a@example.com"}, FIELDNAMES)
    assert key[0] is None
