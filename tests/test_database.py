import json
import sqlite3
from pathlib import Path

from triazh.database.database import (
    create_batch,
    get_batch,
    get_triaged_delivery_state,
    get_triaged_keys,
    has_idempotency_key,
    init_db,
    insert_ticket_outcomes,
    update_batch,
    update_ticket_delivery,
)


def test_init_db_and_batch_lifecycle(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    init_db(db_path)

    create_batch(
        db_path,
        batch_id="batch-1",
        status="running",
        started_at="2026-08-19T07:12:00Z",
        prompt_sha256="p" * 64,
        git_sha="deadbeef",
        release=None,
        config_json=json.dumps({"model": "gpt-5.6-luna"}),
        counts_json=json.dumps({"received": 1}),
        idempotency_key="idem-1",
    )
    assert has_idempotency_key(db_path, "idem-1") is True
    assert has_idempotency_key(db_path, "idem-2") is False

    update_batch(
        db_path,
        batch_id="batch-1",
        status="succeeded",
        finished_at="2026-08-19T07:12:05Z",
        counts_json=json.dumps({"received": 1, "triaged": 1}),
        error=None,
    )

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, finished_at, error FROM batches WHERE batch_id = 'batch-1'"
        ).fetchone()
    assert row == ("succeeded", "2026-08-19T07:12:05Z", None)


def test_get_triaged_keys_only_returns_triaged_outcomes(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "test.db"
    init_db(db_path)
    create_batch(
        db_path,
        batch_id="batch-1",
        status="completed_with_errors",
        started_at="2026-08-19T07:12:00Z",
        prompt_sha256="p" * 64,
        git_sha="deadbeef",
        release=None,
        config_json="{}",
        counts_json="{}",
    )
    insert_ticket_outcomes(
        db_path,
        batch_id="batch-1",
        updated_at="2026-08-19T07:12:05Z",
        rows=[
            {
                "ticket_id": "T01",
                "content_hash": "hash-1",
                "ticket_status": "triaged",
                "category": "bug",
                "urgency": "high",
            },
            {
                "ticket_id": "T02",
                "content_hash": "hash-2",
                "ticket_status": "needs_review",
                "review_reason": "refusal",
            },
            {
                "ticket_id": "T03",
                "content_hash": "hash-3",
                "ticket_status": "not_triaged",
                "review_reason": "retry_exhausted",
            },
        ],
    )

    keys = [
        ("T01", "hash-1"),
        ("T02", "hash-2"),
        ("T03", "hash-3"),
        ("T01", "changed-hash"),
    ]
    assert get_triaged_keys(db_path, keys) == {("T01", "hash-1")}


def test_get_batch_returns_row_or_none(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    init_db(db_path)

    assert get_batch(db_path, "missing") is None

    create_batch(
        db_path,
        batch_id="batch-42",
        status="running",
        started_at="2026-08-19T07:12:00Z",
        prompt_sha256="p" * 64,
        git_sha="deadbeef",
        release="v1.0.0",
        config_json=json.dumps({"model": "gpt-5.6-luna"}),
        counts_json=json.dumps({"received": 1}),
        idempotency_key="idem-42",
    )

    row = get_batch(db_path, "batch-42")
    assert row == {
        "batch_id": "batch-42",
        "idempotency_key": "idem-42",
        "status": "running",
        "started_at": "2026-08-19T07:12:00Z",
        "finished_at": None,
        "prompt_sha256": "p" * 64,
        "git_sha": "deadbeef",
        "release": "v1.0.0",
        "config_json": json.dumps({"model": "gpt-5.6-luna"}),
        "counts_json": json.dumps({"received": 1}),
        "error": None,
    }


def test_update_ticket_delivery_and_constraints(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    init_db(db_path)
    create_batch(
        db_path,
        batch_id="batch-1",
        status="running",
        started_at="2026-08-19T07:12:00Z",
        prompt_sha256="p" * 64,
        git_sha="deadbeef",
        release=None,
        config_json="{}",
        counts_json="{}",
    )
    insert_ticket_outcomes(
        db_path,
        batch_id="batch-1",
        updated_at="2026-08-19T07:12:05Z",
        rows=[
            {
                "ticket_id": "T01",
                "content_hash": "hash-1",
                "ticket_status": "triaged",
                "delivery_status": "pending",
            }
        ],
    )
    update_ticket_delivery(
        db_path,
        batch_id="batch-1",
        ticket_id="T01",
        delivery_status="delivered",
        external_ref="page-123",
        updated_at="2026-08-19T07:12:06Z",
    )
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT delivery_status, external_ref "
            "FROM tickets WHERE batch_id = 'batch-1' AND ticket_id = 'T01'"
        ).fetchone()
    assert row == ("delivered", "page-123")


def test_connect_recreates_schema_when_db_deleted_or_empty(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "app.db"
    assert has_idempotency_key(db_path, "idem-1") is False

    db_path.write_bytes(b"")
    assert get_batch(db_path, "missing") is None


def test_get_triaged_delivery_state_separates_external_ref_presence(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "test.db"
    init_db(db_path)
    for batch_id in ("batch-1", "batch-2"):
        create_batch(
            db_path,
            batch_id=batch_id,
            status="completed_with_errors",
            started_at="2026-08-19T07:12:00Z",
            prompt_sha256="p" * 64,
            git_sha="deadbeef",
            release=None,
            config_json="{}",
            counts_json="{}",
        )

    insert_ticket_outcomes(
        db_path,
        batch_id="batch-1",
        updated_at="2026-08-19T07:12:05Z",
        rows=[
            {
                "ticket_id": "T01",
                "content_hash": "hash-1",
                "ticket_status": "triaged",
                "delivery_status": "failed",
                "category": "bug",
                "urgency": "low",
                "external_ref": None,
            },
            {
                "ticket_id": "T02",
                "content_hash": "hash-2",
                "ticket_status": "triaged",
                "delivery_status": "failed",
                "category": "billing",
                "urgency": "medium",
                "external_ref": None,
            },
            {
                "ticket_id": "T03",
                "content_hash": "hash-3",
                "ticket_status": "needs_review",
                "delivery_status": "failed",
                "review_reason": "refusal",
                "external_ref": None,
            },
        ],
    )
    insert_ticket_outcomes(
        db_path,
        batch_id="batch-2",
        updated_at="2026-08-19T07:13:05Z",
        rows=[
            {
                "ticket_id": "T01",
                "content_hash": "hash-1",
                "ticket_status": "triaged",
                "delivery_status": "delivered",
                "category": "bug",
                "urgency": "low",
                "external_ref": "page-t01",
            },
            {
                "ticket_id": "T02",
                "content_hash": "hash-2",
                "ticket_status": "triaged",
                "delivery_status": "failed",
                "category": "billing",
                "urgency": "high",
                "external_ref": None,
            },
        ],
    )

    delivered, pending_write = get_triaged_delivery_state(
        db_path,
        [
            ("T01", "hash-1"),
            ("T02", "hash-2"),
            ("T03", "hash-3"),
            ("T04", "hash-4"),
        ],
    )
    assert delivered == {("T01", "hash-1")}
    assert pending_write == {
        ("T02", "hash-2"): {"category": "billing", "urgency": "high"}
    }
