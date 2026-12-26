import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai import APIConnectionError
from tenacity import wait_none

from triazh.application.hashing import ticket_key
from triazh.application.settings import Settings
from triazh.application.triage import (
    AbortTracker,
    NotTriagedReason,
    ReviewReason,
    TriageAbortedError,
    TriageProcessor,
)

TICKET_FIELDNAMES = ("ticket_id", "sender", "subject", "body", "received_at")

test_tickets = [
    {
        "ticket_id": "T01",
        "sender": "maria.k@example.com",
        "subject": "Can't log in",
        "body": "I get invalid credentials every time I try.",
        "received_at": "2026-08-19 07:12:00",
    },
]


def make_tickets(count: int) -> list[dict[str, str]]:
    """Create distinct tickets whose subject encodes their position (S0, S1, ...)."""
    return [
        {
            **test_tickets[0],
            "ticket_id": f"T{index:02d}",
            "subject": f"S{index}",
        }
        for index in range(count)
    ]


def make_settings(**overrides: Any) -> Settings:
    """Create Settings without a semaphore attribute."""
    return Settings(
        openai_api_key="test-key",
        system_prompt="test prompt",
        notion_api_key="test-notion-key",
        notion_data_source_id="test-ds-id",
        **overrides,
    )


def make_processor(
    settings: Settings,
    client: MagicMock,
    tickets: list[dict[str, str]],
    semaphore: asyncio.Semaphore | None = None,
) -> TriageProcessor:
    """Create a TriageProcessor with an explicit semaphore."""
    return TriageProcessor(
        settings=settings,
        client=client,
        semaphore=semaphore or asyncio.Semaphore(settings.max_concurrency),
        tickets=tickets,
        ticket_fieldnames=TICKET_FIELDNAMES,
    )


@pytest.fixture
def mock_client() -> MagicMock:
    return MagicMock()


def make_response_output(
    refusal: bool = False, fail: bool = False
) -> MagicMock | None:
    """
    Create a mock response or raise an exception.
    :param refusal: Whether to create a refusal response.
    :param fail: Whether to raise an exception.
    :return: A MagicMock response unless an exception is raised.
    """
    if fail:
        raise APIConnectionError(request=MagicMock())
    content_item = MagicMock()
    content_item.type = "refusal" if refusal else "output_text"
    output = MagicMock()
    output.type = "message"
    output.content = [content_item]
    response = MagicMock()
    response.output = [output]
    response.output_parsed.model_dump.return_value = {
        "category": "bug",
        "urgency": "low",
        "model_reason": "test",
    }
    return response


def test_triage_ticket_retry_after_transient_error(mock_client: MagicMock):
    """Ensure triage_ticket() retries after API connection errors."""
    mock_client.responses.parse = AsyncMock(
        side_effect=APIConnectionError(request=MagicMock())
    )

    async def run() -> None:
        settings = make_settings()
        assert not hasattr(settings, "semaphore")
        processor = make_processor(settings, mock_client, test_tickets)
        processor.triage_ticket.retry.wait = wait_none()
        with pytest.raises(APIConnectionError):
            await processor.triage_ticket(test_tickets[0])

        stats = processor.triage_ticket.statistics
        assert "attempt_number" in stats
        assert stats["attempt_number"] == settings.stop_count

    asyncio.run(run())


def test_triage_tickets_abort_after_consecutive_transient_errors(
    mock_client: MagicMock,
):
    """Ensure triage_tickets() abort current batch after consecutive API connection errors."""
    mock_client.responses.parse = AsyncMock(
        side_effect=APIConnectionError(request=MagicMock())
    )

    async def run() -> None:
        custom_settings = make_settings(abort_count=1, max_concurrency=1)
        processor = make_processor(
            custom_settings, mock_client, make_tickets(3)
        )
        processor.triage_ticket.retry.wait = wait_none()
        with pytest.raises(TriageAbortedError):
            await processor.triage_tickets()

        assert processor.needs_review == []
        assert [ticket["ticket_id"] for ticket in processor.not_triaged] == [
            "T00",
            "T01",
            "T02",
        ]
        assert [ticket["reason"] for ticket in processor.not_triaged] == [
            NotTriagedReason.RETRY_EXHAUSTED,
            NotTriagedReason.ABORTED,
            NotTriagedReason.ABORTED,
        ]

    asyncio.run(run())


def test_triage_tickets_handles_refusal_response(mock_client: MagicMock):
    """Ensure refused tickets are added to TriageProcessor.needs_review with standardized reason."""
    mock_client.responses.parse = AsyncMock(
        return_value=make_response_output(refusal=True)
    )

    async def run() -> None:
        processor = make_processor(make_settings(), mock_client, test_tickets)
        await processor.triage_tickets()
        assert processor.needs_review, (
            "Expected refused ticket to require review."
        )
        assert processor.needs_review[0] == {
            **test_tickets[0],
            "reason": ReviewReason.REFUSAL,
        }

    asyncio.run(run())


def test_triage_tickets_respects_max_concurrency(mock_client: MagicMock):
    """Ensure no more than max_concurrency API calls are in flight at once using the shared semaphore."""
    in_flight = peak = 0

    async def slow_parse(**kwargs):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return make_response_output()

    mock_client.responses.parse = slow_parse

    async def run() -> None:
        custom_settings = make_settings(max_concurrency=2)
        processor = make_processor(
            custom_settings, mock_client, make_tickets(6)
        )
        await processor.triage_tickets()
        assert peak == 2
        assert len(processor.triaged) == 6

    asyncio.run(run())


def test_triage_tickets_shares_semaphore_across_batches(
    mock_client: MagicMock,
):
    """Ensure concurrent TriageProcessor calls sharing a Semaphore respect its limit."""
    in_flight = peak = 0

    async def slow_parse(**kwargs):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return make_response_output()

    mock_client.responses.parse = slow_parse

    async def run() -> None:
        shared_settings = make_settings(max_concurrency=2)
        shared_semaphore = asyncio.Semaphore(2)
        processor_a = make_processor(
            shared_settings,
            mock_client,
            make_tickets(3),
            semaphore=shared_semaphore,
        )
        processor_b = make_processor(
            shared_settings,
            mock_client,
            make_tickets(3),
            semaphore=shared_semaphore,
        )
        await asyncio.gather(
            processor_a.triage_tickets(), processor_b.triage_tickets()
        )
        assert peak == 2
        assert len(processor_a.triaged) == 3
        assert len(processor_b.triaged) == 3

    asyncio.run(run())


def test_triage_tickets_keeps_input_order(mock_client: MagicMock):
    """Ensure results are in input order even when later tickets finish first."""

    async def parse_later_tickets_faster(**kwargs):
        index = int(json.loads(kwargs["input"][1]["content"])["subject"][1:])
        await asyncio.sleep(0.01 * (6 - index))
        return make_response_output()

    mock_client.responses.parse = parse_later_tickets_faster
    tickets = make_tickets(6)

    async def run() -> None:
        custom_settings = make_settings(max_concurrency=6)
        processor = make_processor(custom_settings, mock_client, tickets)
        await processor.triage_tickets()
        assert [row["ticket_id"] for row in processor.triaged] == [
            ticket["ticket_id"] for ticket in tickets
        ]

    asyncio.run(run())


def test_abort_tracker_trips_only_after_consecutive_limit():
    """Ensure AbortTracker trips only when consecutive failures reach limit."""
    tracker = AbortTracker(limit=3)
    assert not tracker.tripped

    tracker.record_failure()
    tracker.record_failure()
    assert not tracker.tripped

    tracker.record_failure()
    assert tracker.tripped


def test_abort_tracker_resets_consecutive_count_on_success():
    """Ensure record_success resets the streak before limit is reached, without untripping once tripped."""
    tracker = AbortTracker(limit=2)
    tracker.record_failure()
    tracker.record_success()
    tracker.record_failure()
    assert not tracker.tripped

    tracker.record_failure()
    assert tracker.tripped

    tracker.record_success()
    assert tracker.tripped


def test_abort_tracker_trip_sets_tripped_immediately():
    """Ensure trip() immediately trips the tracker."""
    tracker = AbortTracker(limit=5)
    tracker.trip()
    assert tracker.tripped


def test_triage_tickets_non_consecutive_transient_errors_do_not_abort(
    mock_client: MagicMock,
):
    """Ensure a successful triage resets the consecutive transient failure streak."""
    mock_client.responses.parse = AsyncMock(
        side_effect=[
            APIConnectionError(request=MagicMock()),
            make_response_output(),
            APIConnectionError(request=MagicMock()),
        ]
    )

    async def run() -> None:
        custom_settings = make_settings(
            abort_count=2, max_concurrency=1, stop_count=1
        )
        processor = make_processor(
            custom_settings, mock_client, make_tickets(3)
        )
        processor.triage_ticket.retry.wait = wait_none()
        await processor.triage_tickets()
        assert len(processor.triaged) == 1
        assert len(processor.not_triaged) == 2
        assert processor.needs_review == []

    asyncio.run(run())


def test_triage_tickets_unexpected_error_aborts_and_reraises(
    mock_client: MagicMock,
):
    """Ensure an unexpected non-retryable error aborts remaining tickets, records not_triaged, and reraises."""
    mock_client.responses.parse = AsyncMock(side_effect=RuntimeError("boom"))

    async def run() -> None:
        custom_settings = make_settings(abort_count=5, max_concurrency=1)
        processor = make_processor(
            custom_settings, mock_client, make_tickets(3)
        )
        with pytest.raises(RuntimeError, match="boom"):
            await processor.triage_tickets()
        assert processor.triaged == []
        assert processor.needs_review == []
        assert [ticket["ticket_id"] for ticket in processor.not_triaged] == [
            "T00",
            "T01",
            "T02",
        ]
        assert all(
            ticket["reason"] == NotTriagedReason.ABORTED
            for ticket in processor.not_triaged
        )

    asyncio.run(run())


def test_triage_tickets_keeps_input_order_for_needs_review(
    mock_client: MagicMock,
):
    """Ensure needs_review results are in input order even when later tickets finish first."""

    async def refuse_later_tickets_faster(**kwargs):
        index = int(json.loads(kwargs["input"][1]["content"])["subject"][1:])
        await asyncio.sleep(0.01 * (4 - index))
        return make_response_output(refusal=True)

    mock_client.responses.parse = refuse_later_tickets_faster
    tickets = make_tickets(4)

    async def run() -> None:
        custom_settings = make_settings(max_concurrency=4)
        processor = make_processor(custom_settings, mock_client, tickets)
        await processor.triage_tickets()
        assert [row["ticket_id"] for row in processor.needs_review] == [
            ticket["ticket_id"] for ticket in tickets
        ]

    asyncio.run(run())


def test_triage_tickets_accumulates_skipped_list(mock_client: MagicMock):
    """Ensure _split_pending collects skipped tickets and skips API calls."""
    tickets = make_tickets(3)
    skipped_key = ticket_key(tickets[1], TICKET_FIELDNAMES)
    mock_client.responses.parse = AsyncMock(
        return_value=make_response_output()
    )

    async def run() -> None:
        processor = TriageProcessor(
            settings=make_settings(),
            client=mock_client,
            semaphore=asyncio.Semaphore(2),
            tickets=tickets,
            ticket_fieldnames=TICKET_FIELDNAMES,
            triaged_keys={skipped_key},
        )
        await processor.triage_tickets()
        assert processor.skipped == [tickets[1]]
        assert [row["ticket_id"] for row in processor.triaged] == [
            "T00",
            "T02",
        ]
        assert mock_client.responses.parse.await_count == 2

    asyncio.run(run())
