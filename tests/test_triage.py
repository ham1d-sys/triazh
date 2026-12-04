import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock

import pytest
from openai import APIConnectionError
from tenacity import wait_none

from triazh.pipeline import Settings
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


@pytest.fixture
def settings() -> Settings:
    return Settings(openai_api_key="test-key", system_prompt="test prompt")


@pytest.fixture
def mock_client() -> MagicMock:
    return MagicMock()


@pytest.fixture
def triage_processor(settings: Settings, mock_client: MagicMock) -> TriageProcessor:
    return TriageProcessor(settings, mock_client, test_tickets, TICKET_FIELDNAMES, triaged_keys=set())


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


def test_triage_ticket_retry_after_transient_error(
    settings: Settings,
    mock_client: MagicMock,
    triage_processor: TriageProcessor,
):
    """Ensure triage_ticket() retries after API connection errors."""
    triage_processor.triage_ticket.retry.wait = wait_none()
    mock_client.responses.parse = AsyncMock(side_effect=APIConnectionError(request=MagicMock()))
    with pytest.raises(APIConnectionError):
        asyncio.run(triage_processor.triage_ticket(test_tickets[0]))

    stats = triage_processor.triage_ticket.statistics
    assert "attempt_number" in stats
    assert stats["attempt_number"] == settings.stop_count


def test_triage_tickets_abort_after_consecutive_transient_errors(
    settings: Settings,
    mock_client: MagicMock,
):
    """Ensure triage_tickets() abort current batch after consecutive API connection errors."""
    custom_settings = replace(settings, abort_count=1, max_concurrency=1)
    processor = TriageProcessor(custom_settings, mock_client, make_tickets(3), TICKET_FIELDNAMES, triaged_keys=set())
    processor.triage_ticket.retry.wait = wait_none()
    mock_client.responses.parse = AsyncMock(side_effect=APIConnectionError(request=MagicMock()))
    with pytest.raises(TriageAbortedError):
        asyncio.run(processor.triage_tickets())

    assert len(processor.needs_review) == 1, "Only the first ticket should have been attempted."
    assert [ticket["ticket_id"] for ticket in processor.unattempted] == ["T01", "T02"]


def test_triage_tickets_handles_refusal_response(
    mock_client: MagicMock,
    triage_processor: TriageProcessor,
):
    """Ensure refused tickets are added to TriageProcessor.needs_review with the correct reason."""
    mock_client.responses.parse = AsyncMock(return_value=make_response_output(refusal=True))
    asyncio.run(triage_processor.triage_tickets())
    assert triage_processor.needs_review, "Expected refused ticket to require review."
    assert triage_processor.needs_review[0] == {
        **test_tickets[0],
        "reason": "Refusal.",
    }


def test_triage_tickets_respects_max_concurrency(
    settings: Settings,
    mock_client: MagicMock,
):
    """Ensure no more than max_concurrency API calls are in flight at once."""
    custom_settings = replace(settings, max_concurrency=2)
    in_flight = peak = 0

    async def slow_parse(**kwargs):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return make_response_output()

    mock_client.responses.parse = slow_parse
    processor = TriageProcessor(custom_settings, mock_client, make_tickets(6), TICKET_FIELDNAMES, triaged_keys=set())
    asyncio.run(processor.triage_tickets())

    assert peak == 2
    assert len(processor.triaged) == 6


def test_triage_tickets_keeps_input_order(
    settings: Settings,
    mock_client: MagicMock,
):
    """Ensure results are in input order even when later tickets finish first."""
    custom_settings = replace(settings, max_concurrency=6)

    async def parse_later_tickets_faster(**kwargs):
        index = int(json.loads(kwargs["input"][1]["content"])["subject"][1:])
        await asyncio.sleep(0.01 * (6 - index))
        return make_response_output()

    mock_client.responses.parse = parse_later_tickets_faster
    tickets = make_tickets(6)
    processor = TriageProcessor(custom_settings, mock_client, tickets, TICKET_FIELDNAMES, triaged_keys=set())
    asyncio.run(processor.triage_tickets())

    assert [row["ticket_id"] for row in processor.triaged] == [ticket["ticket_id"] for ticket in tickets]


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
    settings: Settings,
    mock_client: MagicMock,
):
    """Ensure a successful triage resets the consecutive transient failure streak."""
    custom_settings = replace(settings, abort_count=2, max_concurrency=1, stop_count=1)
    processor = TriageProcessor(custom_settings, mock_client, make_tickets(3), TICKET_FIELDNAMES, triaged_keys=set())
    processor.triage_ticket.retry.wait = wait_none()
    mock_client.responses.parse = AsyncMock(
        side_effect=[
            APIConnectionError(request=MagicMock()),
            make_response_output(),
            APIConnectionError(request=MagicMock()),
        ]
    )

    asyncio.run(processor.triage_tickets())

    assert len(processor.triaged) == 1
    assert len(processor.needs_review) == 2
    assert processor.unattempted == []


def test_triage_tickets_unexpected_error_aborts_and_reraises(
    settings: Settings,
    mock_client: MagicMock,
):
    """Ensure an unexpected non-retryable error aborts remaining tickets, records unattempted, and reraises."""
    custom_settings = replace(settings, abort_count=5, max_concurrency=1)
    processor = TriageProcessor(custom_settings, mock_client, make_tickets(3), TICKET_FIELDNAMES, triaged_keys=set())
    mock_client.responses.parse = AsyncMock(side_effect=RuntimeError("boom"))

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(processor.triage_tickets())

    assert processor.triaged == []
    assert processor.needs_review == []
    assert [ticket["ticket_id"] for ticket in processor.unattempted] == ["T00", "T01", "T02"]


def test_triage_tickets_keeps_input_order_for_needs_review(
    settings: Settings,
    mock_client: MagicMock,
):
    """Ensure needs_review results are in input order even when later tickets finish first."""
    custom_settings = replace(settings, max_concurrency=4)

    async def refuse_later_tickets_faster(**kwargs):
        index = int(json.loads(kwargs["input"][1]["content"])["subject"][1:])
        await asyncio.sleep(0.01 * (4 - index))
        return make_response_output(refusal=True)

    mock_client.responses.parse = refuse_later_tickets_faster
    tickets = make_tickets(4)
    processor = TriageProcessor(custom_settings, mock_client, tickets, TICKET_FIELDNAMES, triaged_keys=set())
    asyncio.run(processor.triage_tickets())

    assert [row["ticket_id"] for row in processor.needs_review] == [ticket["ticket_id"] for ticket in tickets]
