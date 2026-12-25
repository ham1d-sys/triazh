import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import requests

from triazh.application.settings import Settings

logger = logging.getLogger(__name__)

NOTION_PAGES_URL = "https://api.notion.com/v1/pages"
MAX_RICH_TEXT_LENGTH = 2000
MAX_RICH_TEXT_ITEMS = 100
MAX_EMAIL_LENGTH = 200
RETRYABLE_STATUS_CODES = {429, 529}
NON_RETRYABLE_RATE_LIMIT_REASON = "public_api_request_blocked"


@dataclass(frozen=True)
class NotionWriteResult:
    """Outcome of writing a single ticket page to Notion."""

    ticket_id: str
    delivered: bool
    page_id: str | None = None
    error: str | None = None


def chunk_rich_text(text: str) -> list[dict[str, Any]]:
    """Split text into Notion rich_text objects within API size limits."""
    if not text:
        return []
    chunks = [
        text[i : i + MAX_RICH_TEXT_LENGTH]
        for i in range(0, len(text), MAX_RICH_TEXT_LENGTH)
    ]
    if len(chunks) > MAX_RICH_TEXT_ITEMS:
        logger.warning(
            "Truncating Notion rich_text content from %d to %d chunks.",
            len(chunks),
            MAX_RICH_TEXT_ITEMS,
        )
        chunks = chunks[:MAX_RICH_TEXT_ITEMS]
    return [{"text": {"content": chunk}} for chunk in chunks]


def build_notion_properties(
    ticket: dict[str, Any],
    status: str,
) -> dict[str, Any]:
    """Map a ticket dictionary and outcome status to Notion properties."""
    sender = str(ticket["sender"])
    if len(sender) > MAX_EMAIL_LENGTH:
        logger.warning(
            "Ticket %s sender exceeds Notion email limit (%d chars).",
            ticket["ticket_id"],
            MAX_EMAIL_LENGTH,
        )
    properties: dict[str, Any] = {
        "ticket_id": {"title": chunk_rich_text(str(ticket["ticket_id"]))},
        "sender": {"email": sender[:MAX_EMAIL_LENGTH]},
        "subject": {"rich_text": chunk_rich_text(str(ticket["subject"]))},
        "body": {"rich_text": chunk_rich_text(str(ticket["body"]))},
        "received_at": {"date": {"start": str(ticket["received_at"])}},
        "status": {"select": {"name": status}},
    }
    if status == "triaged":
        properties["category"] = {"select": {"name": str(ticket["category"])}}
        properties["urgency"] = {"select": {"name": str(ticket["urgency"])}}
    elif status == "needs_review":
        properties["reason"] = {
            "rich_text": chunk_rich_text(str(ticket.get("reason", "")))
        }
    return properties


def _retry_delay_seconds(response: requests.Response, attempt: int) -> float:
    """Compute retry wait using Retry-After header or exponential backoff."""
    raw_retry_after = response.headers.get("Retry-After")
    if raw_retry_after is not None:
        try:
            return max(0.0, float(raw_retry_after))
        except ValueError:
            pass
    base = float(min(2**attempt, 30))
    return base + random.uniform(0.0, 0.25)


def _is_blocked_rate_limit(response: requests.Response) -> bool:
    """Return True when Notion indicates retrying will never succeed."""
    if response.status_code != 429:
        return False
    try:
        data = response.json()
    except ValueError:
        return False
    additional = data.get("additional_data")
    if not isinstance(additional, dict):
        return False
    return additional.get("rate_limit_reason") == (
        NON_RETRYABLE_RATE_LIMIT_REASON
    )


def _post_page_with_retry(
    *,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout_seconds: int,
    max_attempts: int,
    post_fn: Callable[..., requests.Response],
    sleep_fn: Callable[[float], None],
) -> requests.Response:
    """POST a page to Notion, retrying only retryable 429/529 responses."""
    for attempt in range(max_attempts):
        response = post_fn(
            NOTION_PAGES_URL,
            json=payload,
            headers=headers,
            timeout=timeout_seconds,
        )
        should_retry = (
            response.status_code in RETRYABLE_STATUS_CODES
            and not _is_blocked_rate_limit(response)
        )
        if not should_retry or attempt == max_attempts - 1:
            return response
        delay = _retry_delay_seconds(response, attempt)
        logger.warning(
            "Notion API returned %s; retrying in %.2fs (attempt %d/%d).",
            response.status_code,
            delay,
            attempt + 1,
            max_attempts,
        )
        sleep_fn(delay)
    raise RuntimeError("Unreachable retry loop exit.")


def _write_single_ticket(
    *,
    ticket: dict[str, Any],
    status: str,
    settings: Settings,
    headers: dict[str, str],
    post_fn: Callable[..., requests.Response],
    sleep_fn: Callable[[float], None],
) -> NotionWriteResult:
    """Create a single Notion page for a ticket and capture failures."""
    ticket_id = str(ticket["ticket_id"])
    payload = {
        "parent": {"data_source_id": settings.notion_data_source_id},
        "properties": build_notion_properties(ticket, status),
    }
    try:
        response = _post_page_with_retry(
            payload=payload,
            headers=headers,
            timeout_seconds=settings.notion_timeout_seconds,
            max_attempts=settings.notion_max_attempts,
            post_fn=post_fn,
            sleep_fn=sleep_fn,
        )
    except requests.RequestException as exc:
        error = f"{type(exc).__name__}: {exc}"
        logger.error("Failed to write ticket %s to Notion: %s", ticket_id, exc)
        return NotionWriteResult(
            ticket_id=ticket_id, delivered=False, error=error
        )

    if response.status_code >= 400:
        error = f"HTTP {response.status_code}: {response.text}"
        logger.error(
            "Failed to write ticket %s to Notion: %s", ticket_id, error
        )
        return NotionWriteResult(
            ticket_id=ticket_id, delivered=False, error=error
        )

    try:
        page_id = response.json().get("id")
    except ValueError as exc:
        error = f"Invalid JSON response: {exc}"
        logger.error(
            "Failed to parse Notion response for ticket %s: %s",
            ticket_id,
            error,
        )
        return NotionWriteResult(
            ticket_id=ticket_id, delivered=False, error=error
        )

    if not page_id:
        error = "Notion response missing page id."
        logger.error(
            "Failed to write ticket %s to Notion: %s", ticket_id, error
        )
        return NotionWriteResult(
            ticket_id=ticket_id, delivered=False, error=error
        )

    return NotionWriteResult(
        ticket_id=ticket_id, delivered=True, page_id=str(page_id)
    )


def write_tickets_to_notion(
    *,
    triaged: list[dict[str, Any]],
    needs_review: list[dict[str, Any]],
    settings: Settings,
    on_start: Callable[[str], None] | None = None,
    on_finish: Callable[[NotionWriteResult], None] | None = None,
    post_fn: Callable[..., requests.Response] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> list[NotionWriteResult]:
    """Write triaged and needs_review tickets to Notion, one page each."""
    active_post = post_fn if post_fn is not None else requests.post
    active_sleep = sleep_fn if sleep_fn is not None else time.sleep
    headers = {
        "Authorization": f"Bearer {settings.notion_api_key}",
        "Content-Type": "application/json",
        "Notion-Version": settings.notion_api_version,
    }
    work_items = [
        *((ticket, "triaged") for ticket in triaged),
        *((ticket, "needs_review") for ticket in needs_review),
    ]
    results: list[NotionWriteResult] = []
    for ticket, status in work_items:
        ticket_id = str(ticket["ticket_id"])
        if on_start is not None:
            on_start(ticket_id)
        result = _write_single_ticket(
            ticket=ticket,
            status=status,
            settings=settings,
            headers=headers,
            post_fn=active_post,
            sleep_fn=active_sleep,
        )
        if on_finish is not None:
            on_finish(result)
        results.append(result)
    return results
