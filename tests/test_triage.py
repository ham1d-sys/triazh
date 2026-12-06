import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai import APIConnectionError
from tenacity import wait_none

from triazh.settings import Settings
from triazh.triage import AbortTracker, TriageAbortedError, TriageProcessor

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
    return [{**test_tickets[0], "ticket_id": f"T{index:02d}", "subject": f"S{index}"} for index in range(count)]


def make_settings(**overrides: Any) -> Settings:
    """Create Settings inside the caller's active event loop."""
    return Settings(openai_api_key="test-key", system_prompt="test prompt", **overrides)


@pytest.fixture
def mock_client() -> MagicMock:
    return MagicMock()


def make_response_output(refusal: bool = False, fail: bool = False) -> MagicMock | None:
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
    response.output_parsed.model_dump.return_value = {"category": "bug", "urgency": "low", "model_reason": "test"}
    return response


def test_triage_ticket_retry_after_transient_error(mock_client: MagicMock):
    """Ensure triage_ticket() retries after API connection errors."""
    mock_client.responses.parse = AsyncMock(side_effect=APIConnectionError(request=MagicMock()))

    async def run() -> None:
        settings = make_settings()
        processor = TriageProcessor(settings, mock_client, test_tickets, TICKET_FIELDNAMES)
        processor.triage_ticket.retry.wait = wait_none()
        with pytest.raises(APIConnectionError):
            await processor.triage_ticket(test_tickets[0])

        stats = processor.triage_ticket.statistics
        assert "attempt_number" in stats
        assert stats["attempt_number"] == settings.stop_count

    asyncio.run(run())


def test_triage_tickets_abort_after_consecutive_transient_errors(mock_client: MagicMock):
    """Ensure triage_tickets() abort current batch after consecutive API connection errors."""
    mock_client.responses.parse = AsyncMock(side_effect=APIConnectionError(request=MagicMock()))

    async def run() -> None:
        custom_settings = make_settings(abort_count=1, max_concurrency=1)
        processor = TriageProcessor(custom_settings, mock_client, make_tickets(3), TICKET_FIELDNAMES)
        processor.triage_ticket.retry.wait = wait_none()
        with pytest.raises(TriageAbortedError):
            await processor.triage_tickets()

        assert len(processor.needs_review) == 1, "Only the first ticket should have been attempted."
        assert [ticket["ticket_id"] for ticket in processor.unattempted] == ["T01", "T02"]

    asyncio.run(run())


def test_triage_tickets_handles_refusal_response(mock_client: MagicMock):
    """Ensure refused tickets are added to TriageProcessor.needs_review with the correct reason."""
    mock_client.responses.parse = AsyncMock(return_value=make_response_output(refusal=True))

    async def run() -> None:
        processor = TriageProcessor(make_settings(), mock_client, test_tickets, TICKET_FIELDNAMES)
        await processor.triage_tickets()
        assert processor.needs_review, "Expected refused ticket to require review."
        assert processor.needs_review[0] == {
            **test_tickets[0],
            "reason": "Refusal.",
        }

    asyncio.run(run())


def test_triage_tickets_respects_max_concurrency(mock_client: MagicMock):
    """Ensure no more than max_concurrency API calls are in flight at once using the shared Settings semaphore."""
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
        processor = TriageProcessor(custom_settings, mock_client, make_tickets(6), TICKET_FIELDNAMES)
        await processor.triage_tickets()
        assert peak == 2
        assert len(processor.triaged) == 6

    asyncio.run(run())


def test_triage_tickets_shares_settings_semaphore_across_batches(mock_client: MagicMock):
    """Ensure concurrent TriageProcessor calls sharing Settings share its semaphore."""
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
        processor_a = TriageProcessor(shared_settings, mock_client, make_tickets(3), TICKET_FIELDNAMES)
        processor_b = TriageProcessor(shared_settings, mock_client, make_tickets(3), TICKET_FIELDNAMES)
        await asyncio.gather(processor_a.triage_tickets(), processor_b.triage_tickets())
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
        processor = TriageProcessor(custom_settings, mock_client, tickets, TICKET_FIELDNAMES)
        await processor.triage_tickets()
        assert [row["ticket_id"] for row in processor.triaged] == [ticket["ticket_id"] for ticket in tickets]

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


def test_triage_tickets_non_consecutive_transient_errors_do_not_abort(mock_client: MagicMock):
    """Ensure a successful triage resets the consecutive transient failure streak."""
    mock_client.responses.parse = AsyncMock(
        side_effect=[
            APIConnectionError(request=MagicMock()),
            make_response_output(),
            APIConnectionError(request=MagicMock()),
        ]
    )

    async def run() -> None:
        custom_settings = make_settings(abort_count=2, max_concurrency=1, stop_count=1)
        processor = TriageProcessor(custom_settings, mock_client, make_tickets(3), TICKET_FIELDNAMES)
        processor.triage_ticket.retry.wait = wait_none()
        await processor.triage_tickets()
        assert len(processor.triaged) == 1
        assert len(processor.needs_review) == 2
        assert processor.unattempted == []

    asyncio.run(run())


def test_triage_tickets_unexpected_error_aborts_and_reraises(mock_client: MagicMock):
    """Ensure an unexpected non-retryable error aborts remaining tickets, records unattempted, and reraises."""
    mock_client.responses.parse = AsyncMock(side_effect=RuntimeError("boom"))

    async def run() -> None:
        custom_settings = make_settings(abort_count=5, max_concurrency=1)
        processor = TriageProcessor(custom_settings, mock_client, make_tickets(3), TICKET_FIELDNAMES)
        with pytest.raises(RuntimeError, match="boom"):
            await processor.triage_tickets()
        assert processor.triaged == []
        assert processor.needs_review == []
        assert [ticket["ticket_id"] for ticket in processor.unattempted] == ["T00", "T01", "T02"]

    asyncio.run(run())


def test_triage_tickets_keeps_input_order_for_needs_review(mock_client: MagicMock):
    """Ensure needs_review results are in input order even when later tickets finish first."""

    async def refuse_later_tickets_faster(**kwargs):
        index = int(json.loads(kwargs["input"][1]["content"])["subject"][1:])
        await asyncio.sleep(0.01 * (4 - index))
        return make_response_output(refusal=True)

    mock_client.responses.parse = refuse_later_tickets_faster
    tickets = make_tickets(4)

    async def run() -> None:
        custom_settings = make_settings(max_concurrency=4)
        processor = TriageProcessor(custom_settings, mock_client, tickets, TICKET_FIELDNAMES)
        await processor.triage_tickets()
        assert [row["ticket_id"] for row in processor.needs_review] == [ticket["ticket_id"] for ticket in tickets]

    asyncio.run(run())
