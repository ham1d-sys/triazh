from triazh.application.manifest import DeliveryStatus, RunStatus

run_status = ", ".join(f"'{status.value}'" for status in RunStatus)
delivery_status = ", ".join(f"'{status.value}'" for status in DeliveryStatus)

SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    status TEXT NOT NULL CHECK (
        status IN ({run_status})
    ),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    prompt_sha256 TEXT NOT NULL,
    git_sha TEXT NOT NULL,
    release TEXT,
    config_json TEXT NOT NULL,
    counts_json TEXT NOT NULL,
    error TEXT
);

CREATE TABLE IF NOT EXISTS tickets (
    batch_id TEXT NOT NULL,
    ticket_id TEXT NOT NULL,
    content_hash TEXT,
    ticket_status TEXT NOT NULL CHECK (
        ticket_status IN ('invalid', 'skipped', 'triaged',
                          'needs_review', 'not_triaged')
    ),
    delivery_status TEXT NOT NULL DEFAULT 'pending' CHECK (
        delivery_status IN ({delivery_status})
    ),
    category TEXT,
    urgency TEXT,
    review_reason TEXT,
    external_ref TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (batch_id, ticket_id),
    FOREIGN KEY (batch_id) REFERENCES batches(batch_id)
);
"""
