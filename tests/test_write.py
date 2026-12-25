import logging
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from triazh.application.settings import Settings
from triazh.application.write import (
    MAX_RICH_TEXT_ITEMS,
    MAX_RICH_TEXT_LENGTH,
    NOTION_PAGES_URL,
    build_notion_properties,
    chunk_rich_text,
    write_tickets_to_notion,
)


def _make_settings(**overrides: Any) -> Settings:
    return Settings(
        openai_api_key="test-openai-key",
        system_prompt="test prompt",
        notion_api_key="test-notion-key",
        notion_data_source_id="ds-123",
        **overrides,
    )


def _make_response(
    status_code: int,
    json_data: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    text: str = "",
) -> MagicMock:
    response = MagicMock(spec=requests.Response)
    response.status_code = status_code
    response.headers = headers or {}
    response.text = text
    if json_data is None:
        response.json.side_effect = ValueError("No JSON")
    else:
        response.json.return_value = json_data
    return response


def _ticket(ticket_id: str = "T01", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ticket_id": ticket_id,
        "sender": "maria.k@example.com",
        "subject": "Can't log in",
        "body": "I get invalid credentials every time I try.",
        "received_at": "2026-08-19T07:12:00Z",
    }
    return {**base, **overrides}


def test_build_notion_properties_for_triaged_and_needs_review() -> None:
    triaged_props = build_notion_properties(
        _ticket(category="bug", urgency="high"), "triaged"
    )
    assert triaged_props["ticket_id"] == {
        "title": [{"text": {"content": "T01"}}]
    }
    assert triaged_props["sender"] == {"email": "maria.k@example.com"}
    assert triaged_props["received_at"] == {
        "date": {"start": "2026-08-19T07:12:00Z"}
    }
    assert triaged_props["status"] == {"select": {"name": "triaged"}}
    assert triaged_props["category"] == {"select": {"name": "bug"}}
    assert triaged_props["urgency"] == {"select": {"name": "high"}}
    assert "reason" not in triaged_props

    review_props = build_notion_properties(
        _ticket("T02", reason="refusal"), "needs_review"
    )
    assert review_props["status"] == {"select": {"name": "needs_review"}}
    assert review_props["reason"] == {
        "rich_text": [{"text": {"content": "refusal"}}]
    }
    assert "category" not in review_props
    assert "urgency" not in review_props


def test_chunk_rich_text_splits_long_body_and_caps_items(
    caplog: pytest.LogCaptureFixture,
) -> None:
    long_body = "a" * (MAX_RICH_TEXT_LENGTH * 2 + 123)
    chunks = chunk_rich_text(long_body)
    assert len(chunks) == 3
    assert [len(item["text"]["content"]) for item in chunks] == [
        MAX_RICH_TEXT_LENGTH,
        MAX_RICH_TEXT_LENGTH,
        123,
    ]

    huge_body = "b" * (MAX_RICH_TEXT_LENGTH * (MAX_RICH_TEXT_ITEMS + 2))
    with caplog.at_level(logging.WARNING, logger="triazh.application.write"):
        capped = chunk_rich_text(huge_body)
    assert len(capped) == MAX_RICH_TEXT_ITEMS
    assert any("Truncating" in record.message for record in caplog.records)


def test_write_tickets_sends_both_statuses_and_tracks_callbacks() -> None:
    settings = _make_settings()
    calls: list[dict[str, Any]] = []
    started: list[str] = []
    finished: list[str] = []

    def fake_post(url: str, **kwargs: Any) -> MagicMock:
        calls.append({"url": url, **kwargs})
        page_num = len(calls)
        return _make_response(200, {"id": f"page-{page_num}"})

    results = write_tickets_to_notion(
        triaged=[_ticket("T01", category="bug", urgency="low")],
        needs_review=[_ticket("T02", reason="refusal")],
        settings=settings,
        on_start=started.append,
        on_finish=lambda item: finished.append(item.ticket_id),
        post_fn=fake_post,
        sleep_fn=lambda _: None,
    )

    assert started == ["T01", "T02"]
    assert finished == ["T01", "T02"]
    assert [(r.ticket_id, r.delivered, r.page_id) for r in results] == [
        ("T01", True, "page-1"),
        ("T02", True, "page-2"),
    ]
    assert calls[0]["url"] == NOTION_PAGES_URL
    assert calls[0]["headers"]["Notion-Version"] == "2026-12-01"
    assert calls[0]["headers"]["Authorization"] == "Bearer test-notion-key"
    assert calls[0]["json"]["parent"] == {"data_source_id": "ds-123"}


def test_write_tickets_retries_429_with_retry_after() -> None:
    sleeps: list[float] = []
    responses = iter(
        [
            _make_response(
                429,
                {"additional_data": {"rate_limit_reason": "rate_limited"}},
                headers={"Retry-After": "2"},
            ),
            _make_response(200, {"id": "page-ok"}),
        ]
    )

    results = write_tickets_to_notion(
        triaged=[_ticket("T01", category="bug", urgency="low")],
        needs_review=[],
        settings=_make_settings(),
        post_fn=lambda *args, **kwargs: next(responses),
        sleep_fn=sleeps.append,
    )

    assert sleeps == [2.0]
    assert results[0].delivered is True
    assert results[0].page_id == "page-ok"


def test_write_tickets_does_not_retry_blocked_429() -> None:
    attempts = 0

    def fake_post(*args: Any, **kwargs: Any) -> MagicMock:
        nonlocal attempts
        attempts += 1
        return _make_response(
            429,
            {
                "additional_data": {
                    "rate_limit_reason": "public_api_request_blocked"
                }
            },
            text="blocked",
        )

    results = write_tickets_to_notion(
        triaged=[_ticket("T01", category="bug", urgency="low")],
        needs_review=[],
        settings=_make_settings(),
        post_fn=fake_post,
        sleep_fn=lambda _: None,
    )

    assert attempts == 1
    assert results[0].delivered is False
    assert results[0].page_id is None


def test_write_tickets_logs_api_and_request_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    responses = iter(
        [
            _make_response(500, text="internal error"),
            requests.ConnectionError("network down"),
        ]
    )

    def fake_post(*args: Any, **kwargs: Any) -> MagicMock:
        item = next(responses)
        if isinstance(item, Exception):
            raise item
        return item

    with caplog.at_level(logging.ERROR, logger="triazh.application.write"):
        results = write_tickets_to_notion(
            triaged=[_ticket("T01", category="bug", urgency="low")],
            needs_review=[_ticket("T02", reason="refusal")],
            settings=_make_settings(),
            post_fn=fake_post,
            sleep_fn=lambda _: None,
        )

    assert [(r.ticket_id, r.delivered, r.page_id) for r in results] == [
        ("T01", False, None),
        ("T02", False, None),
    ]
    assert len(caplog.records) == 2
