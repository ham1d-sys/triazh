from __future__ import annotations

import asyncio
import json
from logging import getLogger
from typing import TYPE_CHECKING, Literal

from openai import AsyncOpenAI
from pydantic import BaseModel
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from triazh.hashing import ticket_key

if TYPE_CHECKING:
    from triazh.pipeline import Settings


logger = getLogger(__name__)


class TriageAbortedError(Exception):
    """Raised when triage is aborted after consecutive transient API failures."""


class TriageSchema(BaseModel):
    """Define JSON output schema"""
    category: Literal["billing", "bug", "feature_request", "spam", "other"]
    urgency: Literal["low", "medium", "high"]
    model_reason: str


class Triaged(BaseModel):
    triage: TriageSchema


class NeedsReview(BaseModel):
    review_reason: str

  
TriageResult = Triaged | NeedsReview

class TriageProcessor:
    """Triage tickets."""

    def __init__(
        self,
        settings: Settings,
        client: AsyncOpenAI,
        tickets: list[dict[str, str]],
        ticket_fieldnames: tuple[str, ...],
        triaged_keys: set[tuple[str, str]],
    ):
        self.settings = settings
        self.client = client
        self.tickets = tickets
        self.ticket_fieldnames = ticket_fieldnames
        self.triaged_keys = triaged_keys
        self.triaged: list[dict[str, str]] = []
        self.needs_review: list[dict[str, str]] = []
        self.skipped = 0
        self.attempted_keys: set[tuple[str, str]] = set()
        self.unattempted: list[dict[str, str]] = []
        self.triage_ticket = retry(
            retry=retry_if_exception_type(self.settings.retry_exceptions),
            wait=wait_exponential_jitter(
                initial=self.settings.initial_wait, max=self.settings.max_wait),
            stop=stop_after_attempt(self.settings.stop_count),
            reraise=True,
        )(self._triage_ticket_once)

    def _ticket_row(self, ticket: dict[str, str], **extra: str) -> dict[str, str]:
        return {**{name: ticket[name] for name in self.ticket_fieldnames}, **extra}

    def _mark_attempted(self, ticket: dict[str, str]) -> None:
        self.attempted_keys.add(ticket_key(ticket, self.ticket_fieldnames))

    def _record_needs_review(self, ticket: dict[str, str], reason: str) -> None:
        self.needs_review.append(self._ticket_row(ticket, reason=reason))
        self._mark_attempted(ticket)

    async def _triage_ticket_once(self, ticket: dict[str, str]) -> TriageResult:
        """Triage a single ticket using the OpenAI API."""
        response = await self.client.responses.parse(
            model=self.settings.model,
            input=[
                {
                    "role": "system",
                    "content": self.settings.system_prompt,
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {name: ticket[name]
                            for name in self.settings.llm_ticket_fields},
                        ensure_ascii=False,
                    ),
                },
            ],
            text_format=TriageSchema,
        )
        for output in response.output:
            if output.type != "message":
                continue

            for item in output.content:
                if item.type == "refusal":
                    return NeedsReview(review_reason="Refusal.")
                if response.output_parsed is None:
                    return NeedsReview(review_reason="No usable response.")
                return Triaged(triage=TriageSchema(**response.output_parsed.model_dump()))

        return NeedsReview(
            review_reason="No usable response."
        )

    async def triage_tickets(self) -> None:
        """Triage tickets concurrently (at most max_concurrency API calls at a time) using the OpenAI API."""
        semaphore = asyncio.Semaphore(self.settings.max_concurrency)
        unclassified_count = 0
        consecutive_failures = 0
        aborted = False

        async def triage_with_limit(ticket: dict[str, str]) -> None:
            nonlocal unclassified_count, consecutive_failures, aborted
            async with semaphore:
                if aborted:
                    return

                try:
                    triage_result = await self.triage_ticket(ticket)
                except self.settings.retry_exceptions as e:
                    unclassified_count += 1
                    self._record_needs_review(
                        ticket,
                        f"{type(e).__name__} after {self.settings.stop_count} triage attempts.",
                    )
                    consecutive_failures += 1
                    if consecutive_failures >= self.settings.abort_count:
                        aborted = True
                except Exception:
                    aborted = True
                    raise
                else:
                    if isinstance(triage_result, Triaged):
                        self.triaged.append(self._ticket_row(ticket, **triage_result.triage.model_dump()))
                        self._mark_attempted(ticket)
                    else:
                        unclassified_count += 1
                        self._record_needs_review(ticket, triage_result.review_reason)
                    consecutive_failures = 0

        pending = []
        for ticket in self.tickets:
            if ticket_key(ticket, self.ticket_fieldnames) in self.triaged_keys:
                self.skipped += 1
            else:
                pending.append(ticket)

        results = await asyncio.gather(*(triage_with_limit(ticket) for ticket in pending), return_exceptions=True)

        order = {ticket_key(ticket, self.ticket_fieldnames): index for index, ticket in enumerate(self.tickets)}
        for rows in (self.triaged, self.needs_review):
            rows.sort(key=lambda row: order[ticket_key(row, self.ticket_fieldnames)])

        if unclassified_count:
            logger.warning(
                f"{unclassified_count} tickets couldn't be classified. Review them in `needs_review.csv`.")

        if aborted:
            self.unattempted = [
                ticket
                for ticket in pending
                if ticket_key(ticket, self.ticket_fieldnames) not in self.attempted_keys
            ]
            unexpected_error = next(
                (result for result in results if isinstance(result, BaseException)), None)
            if unexpected_error is not None:
                raise unexpected_error

            raise TriageAbortedError(
                f"Hit {self.settings.abort_count} consecutive API connection, rate-limit or internal server errors"
            )
