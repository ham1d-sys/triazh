import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from triazh.application.hashing import TicketKey
from triazh.database.db_schema import SCHEMA_SQL


@contextmanager
def _connect(db_path: Path | str) -> Generator[sqlite3.Connection]:
    """Open a SQLite connection and ensure schema exists for new/empty DBs."""
    path = Path(db_path)
    needs_init = not path.exists() or path.stat().st_size == 0
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        if needs_init:
            conn.executescript(SCHEMA_SQL)
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str = "app.db") -> None:
    """Create database tables if they do not exist."""
    with _connect(db_path) as conn:
        conn.executescript(SCHEMA_SQL)


def get_batch(db_path: Path | str, batch_id: str) -> dict[str, Any] | None:
    """Return all columns for a batch by ID, or None if missing."""
    with _connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT batch_id, idempotency_key, status, started_at,
                   finished_at, prompt_sha256, git_sha, release,
                   config_json, counts_json, error
            FROM batches
            WHERE batch_id = ?
            """,
            (batch_id,),
        ).fetchone()
        return dict(row) if row is not None else None


def has_idempotency_key(db_path: Path | str, idempotency_key: str) -> bool:
    """Return True if a batch with the given idempotency key already exists."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM batches WHERE idempotency_key = ? LIMIT 1",
            (idempotency_key,),
        ).fetchone()
        return row is not None


def get_triaged_keys(
    db_path: Path | str, keys: list[TicketKey]
) -> set[TicketKey]:
    """Return the subset of keys that already have a 'triaged' outcome in the database."""
    if not keys:
        return set()

    candidate_ids = sorted(
        {ticket_id for ticket_id, _ in keys if ticket_id is not None}
    )
    if not candidate_ids:
        return set()

    placeholders = ", ".join("?" for _ in candidate_ids)
    key_set = set(keys)
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT ticket_id, content_hash FROM tickets "
            f"WHERE ticket_status = 'triaged' AND ticket_id IN ({placeholders})",
            candidate_ids,
        ).fetchall()
    return {
        (ticket_id, content_hash)
        for ticket_id, content_hash in rows
        if (ticket_id, content_hash) in key_set
    }


def get_triaged_delivery_state(
    db_path: Path | str, keys: list[TicketKey]
) -> tuple[set[TicketKey], dict[TicketKey, dict[str, str | None]]]:
    """Return delivered keys and pending-write metadata for triaged keys."""
    if not keys:
        return set(), {}

    candidate_ids = sorted(
        {ticket_id for ticket_id, _ in keys if ticket_id is not None}
    )
    if not candidate_ids:
        return set(), {}

    placeholders = ", ".join("?" for _ in candidate_ids)
    key_set = set(keys)
    with _connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT ticket_id, content_hash, external_ref, category, urgency "
            f"FROM tickets "
            f"WHERE ticket_status = 'triaged' "
            f"AND ticket_id IN ({placeholders}) "
            f"ORDER BY updated_at DESC",
            candidate_ids,
        ).fetchall()

    delivered_keys: set[TicketKey] = set()
    pending_write_by_key: dict[TicketKey, dict[str, str | None]] = {}
    for ticket_id, content_hash, external_ref, category, urgency in rows:
        key = (ticket_id, content_hash)
        if key not in key_set:
            continue
        if external_ref:
            delivered_keys.add(key)
            pending_write_by_key.pop(key, None)
        elif key not in delivered_keys and key not in pending_write_by_key:
            pending_write_by_key[key] = {
                "category": category,
                "urgency": urgency,
            }
    return delivered_keys, pending_write_by_key


def create_batch(
    db_path: Path | str,
    *,
    batch_id: str,
    status: str,
    started_at: str,
    prompt_sha256: str,
    git_sha: str,
    release: str | None,
    config_json: str,
    counts_json: str,
    idempotency_key: str | None = None,
) -> None:
    """Insert a new batch row."""
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO batches (
                batch_id, idempotency_key, status, started_at,
                prompt_sha256, git_sha, release, config_json, counts_json
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                idempotency_key,
                status,
                started_at,
                prompt_sha256,
                git_sha,
                release,
                config_json,
                counts_json,
            ),
        )


def update_batch(
    db_path: Path | str,
    *,
    batch_id: str,
    status: str,
    finished_at: str,
    counts_json: str,
    error: str | None = None,
) -> None:
    """Update a batch row with its final status, counts, finish time, and optional error."""
    with _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE batches
            SET status = ?, finished_at = ?, counts_json = ?, error = ?
            WHERE batch_id = ?
            """,
            (status, finished_at, counts_json, error, batch_id),
        )


def insert_ticket_outcomes(
    db_path: Path | str,
    *,
    batch_id: str,
    rows: list[dict[str, Any]],
    updated_at: str,
) -> None:
    """Persist per-ticket outcomes for a batch."""
    if not rows:
        return

    params = [
        (
            batch_id,
            row["ticket_id"],
            row.get("content_hash"),
            row["ticket_status"],
            row.get("delivery_status", "pending"),
            row.get("category"),
            row.get("urgency"),
            row.get("review_reason"),
            row.get("external_ref"),
            updated_at,
        )
        for row in rows
    ]
    with _connect(db_path) as conn:
        conn.executemany(
            """
            INSERT OR IGNORE INTO tickets (
                batch_id, ticket_id, content_hash, ticket_status,
                delivery_status, category, urgency, review_reason,
                external_ref, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            params,
        )


def update_ticket_delivery(
    db_path: Path | str,
    *,
    batch_id: str,
    ticket_id: str,
    delivery_status: str,
    external_ref: str | None = None,
    updated_at: str,
) -> None:
    """Update a ticket's Notion delivery status and optional page reference."""
    with _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE tickets
            SET delivery_status = ?, external_ref = ?, updated_at = ?
            WHERE batch_id = ? AND ticket_id = ?
            """,
            (
                delivery_status,
                external_ref,
                updated_at,
                batch_id,
                ticket_id,
            ),
        )
