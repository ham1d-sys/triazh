import asyncio
import json
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI

from triazh.api.schema import EventSchema, TicketSchema
from triazh.application.batch_init import utc_now_iso
from triazh.application.hashing import ticket_key
from triazh.application.manifest import (
    CountsInfo,
    DeliveryStatus,
    Manifest,
    RunStatus,
)
from triazh.application.outcomes import build_outcome_rows
from triazh.application.settings import Settings
from triazh.application.triage import TriageAbortedError, TriageProcessor
from triazh.application.validate import (
    TICKET_FIELDNAMES,
    ticket_to_dict,
    validate_tickets,
)
from triazh.application.write import (
    NotionWriteResult,
    write_tickets_to_notion,
)
from triazh.database.database import (
    get_triaged_delivery_state,
    insert_ticket_outcomes,
    update_batch,
    update_ticket_delivery,
)

module_logger = logging.getLogger(__name__)

ValidateFn = Callable[
    [list[TicketSchema]],
    tuple[list[TicketSchema], list[dict[str, Any]]],
]


@dataclass(frozen=True)
class BatchRunResult:
    """Final outcome of running triage on a ticket batch."""

    batch_id: str
    status: RunStatus
    error: str | None = None


async def process_batch(
    *,
    db_path: Path | str,
    settings: Settings,
    semaphore: asyncio.Semaphore,
    client: AsyncOpenAI,
    data: EventSchema,
    manifest: Manifest,
    validate_fn: ValidateFn = validate_tickets,
    log: logging.Logger = module_logger,
) -> BatchRunResult:
    """Validate, deduplicate, triage, persist, and write a ticket batch."""
    valid_tickets, invalid_tickets = validate_fn(data.tickets)
    valid_dicts = [ticket_to_dict(ticket) for ticket in valid_tickets]
    valid_keys = [
        ticket_key(ticket, TICKET_FIELDNAMES) for ticket in valid_dicts
    ]
    delivered_keys, pending_write_by_key = get_triaged_delivery_state(
        db_path, valid_keys
    )
    pending_write_tickets: list[dict[str, Any]] = []
    triage_candidates: list[dict[str, str]] = []
    for ticket in valid_dicts:
        key = ticket_key(ticket, TICKET_FIELDNAMES)
        if key in pending_write_by_key:
            pending_write_tickets.append(
                {**ticket, **pending_write_by_key[key]}
            )
        else:
            triage_candidates.append(ticket)

    processor = TriageProcessor(
        settings=settings,
        client=client,
        semaphore=semaphore,
        tickets=triage_candidates,
        ticket_fieldnames=TICKET_FIELDNAMES,
        triaged_keys=delivered_keys,
    )

    status: RunStatus | None = None
    error: str | None = None
    try:
        await processor.triage_tickets()
    except TriageAbortedError as exc:
        status = RunStatus.FAILED
        error = str(exc)
    except Exception as exc:
        status = RunStatus.FAILED
        error = f"{type(exc).__name__}: {exc}"

    counts = CountsInfo(
        received=len(data.tickets),
        invalid=len(invalid_tickets),
        skipped=len(processor.skipped),
        triaged=len(processor.triaged) + len(pending_write_tickets),
        needs_review=len(processor.needs_review),
        not_triaged=len(processor.not_triaged),
    )
    accounted = (
        counts.invalid
        + counts.skipped
        + counts.triaged
        + counts.needs_review
        + counts.not_triaged
    )
    if accounted != counts.received:
        status = RunStatus.FAILED
        error = "Count mismatch."
        log.warning(
            f"Batch {manifest.batch_id} count mismatch: "
            f"accounted={accounted}, received={counts.received}."
        )
    elif status is None:
        has_errors = bool(
            counts.invalid or counts.needs_review or counts.not_triaged
        )
        status = (
            RunStatus.COMPLETED_WITH_ERRORS
            if has_errors
            else RunStatus.SUCCEEDED
        )

    finished_at = utc_now_iso()
    outcome_rows = build_outcome_rows(
        invalid_tickets, pending_write_tickets, processor
    )
    insert_ticket_outcomes(
        db_path,
        batch_id=manifest.batch_id,
        rows=outcome_rows,
        updated_at=finished_at,
    )

    triaged_to_write = [*processor.triaged, *pending_write_tickets]
    if triaged_to_write or processor.needs_review:

        def _mark_writing(ticket_id: str) -> None:
            update_ticket_delivery(
                db_path,
                batch_id=manifest.batch_id,
                ticket_id=ticket_id,
                delivery_status=DeliveryStatus.WRITING.value,
                external_ref=None,
                updated_at=utc_now_iso(),
            )

        def _mark_finished(result: NotionWriteResult) -> None:
            delivery = (
                DeliveryStatus.DELIVERED
                if result.delivered
                else DeliveryStatus.FAILED
            )
            update_ticket_delivery(
                db_path,
                batch_id=manifest.batch_id,
                ticket_id=result.ticket_id,
                delivery_status=delivery.value,
                external_ref=result.page_id,
                updated_at=utc_now_iso(),
            )

        write_results = await asyncio.to_thread(
            write_tickets_to_notion,
            triaged=triaged_to_write,
            needs_review=processor.needs_review,
            settings=settings,
            on_start=_mark_writing,
            on_finish=_mark_finished,
        )
        failed_writes = sum(1 for item in write_results if not item.delivered)
        if failed_writes:
            notion_error = (
                f"{failed_writes} ticket(s) failed to write to Notion."
            )
            error = f"{error}; {notion_error}" if error else notion_error
            if status != RunStatus.FAILED:
                status = RunStatus.COMPLETED_WITH_ERRORS

    finished_at = utc_now_iso()
    manifest.status = status
    manifest.counts = counts
    manifest.needs_review_breakdown = dict(
        Counter(row["reason"] for row in processor.needs_review)
    )
    manifest.finished_at = finished_at
    manifest.error = error

    update_batch(
        db_path,
        batch_id=manifest.batch_id,
        status=status.value,
        finished_at=finished_at,
        counts_json=json.dumps(asdict(counts)),
        error=error,
    )
    return BatchRunResult(
        batch_id=manifest.batch_id,
        status=status,
        error=error,
    )
