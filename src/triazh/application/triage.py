from __future__ import annotations

import asyncio
import json
from enum import StrEnum
from logging import getLogger
from typing import TYPE_CHECKING

from openai import AsyncOpenAI
from pydantic import BaseModel
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from triazh.api.schema import TriageSchema
from triazh.application.hashing import TicketKey, ticket_key

if TYPE_CHECKING:
    from triazh.application.settings import Settings


logger = getLogger(__name__)


class TriageAbortedError(Exception):
    """Raised when triage is aborted after consecutive transient API failures."""


class ReviewReason(StrEnum):
    """Reasons a triaged ticket requires human review."""

    REFUSAL = "refusal"
    USELESS_RESPONSE = "useless_response"


class NotTriagedReason(StrEnum):
    """Reasons a ticket was not triaged."""

    RETRY_EXHAUSTED = "retry_exhausted"
    ABORTED = "aborted"


class Triaged(BaseModel):
    triage: TriageSchema


class NeedsReview(BaseModel):
    review_reason: ReviewReason


TriageResult = Triaged | NeedsReview


class AbortTracker:
    """Counts consecutive failures and says when to stop."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.consecutive = 0
        self._tripped = False

    def record_success(self) -> None:
        self.consecutive = 0

    def record_failure(self) -> None:
        self.consecutive += 1
        if self.consecutive >= self.limit:
            self._tripped = True

    def trip(self) -> None:
        self._tripped = True

    @property
    def tripped(self) -> bool:
        return self._tripped


class TriageProcessor:
    """Triage tickets."""

    def __init__(
        self,
        settings: Settings,
        client: AsyncOpenAI,
        semaphore: asyncio.Semaphore,
        tickets: list[dict[str, str]],
        ticket_fieldnames: tuple[str, ...],
        triaged_keys: set[TicketKey] | None = None,
    ):
        self.settings = settings
        self.client = client
        self.semaphore = semaphore
        self.tickets = tickets
        self.ticket_fieldnames = ticket_fieldnames
        self.triaged_keys = triaged_keys if triaged_keys is not None else set()
        self.triaged: list[dict[str, str]] = []
        self.needs_review: list[dict[str, str]] = []
        self.not_triaged: list[dict[str, str]] = []
        self.skipped: list[dict[str, str]] = []
        self.attempted_keys: set[TicketKey] = set()
        self.triage_ticket = retry(
            retry=retry_if_exception_type(self.settings.retry_exceptions),
            wait=wait_exponential_jitter(
                initial=self.settings.initial_wait, max=self.settings.max_wait
            ),
            stop=stop_after_attempt(self.settings.stop_count),
            reraise=True,
        )(self._triage_ticket_once)

    def _ticket_row(
        self, ticket: dict[str, str], **extra: str
    ) -> dict[str, str]:
        return {
            **{name: ticket[name] for name in self.ticket_fieldnames},
            **extra,
        }

    def _mark_attempted(self, ticket: dict[str, str]) -> None:
        self.attempted_keys.add(ticket_key(ticket, self.ticket_fieldnames))

    def _record_needs_review(
        self, ticket: dict[str, str], reason: str
    ) -> None:
        self.needs_review.append(self._ticket_row(ticket, reason=reason))
        self._mark_attempted(ticket)

    async def _triage_ticket_once(
        self, ticket: dict[str, str]
    ) -> TriageResult:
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
                        {
                            name: ticket[name]
                            for name in self.settings.llm_ticket_fields
                        },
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
                    return NeedsReview(review_reason=ReviewReason.REFUSAL)
                if response.output_parsed is None:
                    return NeedsReview(
                        review_reason=ReviewReason.USELESS_RESPONSE
                    )
                return Triaged(
                    triage=TriageSchema(**response.output_parsed.model_dump())
                )

        return NeedsReview(review_reason=ReviewReason.USELESS_RESPONSE)

    def _split_pending(self) -> list[dict[str, str]]:
        """Separate already-triaged tickets from pending ones."""
        pending = []
        for ticket in self.tickets:
            if ticket_key(ticket, self.ticket_fieldnames) in self.triaged_keys:
                self.skipped.append(ticket)
            else:
                pending.append(ticket)
        return pending

    def _sort_in_input_order(self) -> None:
        """Restore triaged, needs_review, and not_triaged lists to input ticket order."""
        order = {
            ticket_key(ticket, self.ticket_fieldnames): index
            for index, ticket in enumerate(self.tickets)
        }
        for rows in (self.triaged, self.needs_review, self.not_triaged):
            rows.sort(
                key=lambda row: order[ticket_key(row, self.ticket_fieldnames)]
            )

    def _finish_aborted(
        self,
        results: list[None | BaseException],
    ) -> None:
        """Record unattempted tickets and raise the error that aborted triage."""
        unexpected_error = next(
            (
                result
                for result in results
                if isinstance(result, BaseException)
            ),
            None,
        )
        if unexpected_error is not None:
            raise unexpected_error

        raise TriageAbortedError(
            f"Hit {self.settings.abort_count} consecutive API connection, "
            "rate-limit or internal server errors"
        )

    async def triage_tickets(self) -> None:
        """Triage tickets concurrently (at most max_concurrency API calls at a time) using the OpenAI API."""
        pending = self._split_pending()
        semaphore = self.semaphore
        tracker = AbortTracker(self.settings.abort_count)

        async def triage_with_limit(ticket: dict[str, str]) -> None:
            async with semaphore:
                if tracker.tripped:
                    return

                try:
                    triage_result = await self.triage_ticket(ticket)
                except self.settings.retry_exceptions as e:
                    logger.warning(
                        f"Ticket {ticket.get('ticket_id')} failed with "
                        f"{type(e).__name__} "
                        f"after {self.settings.stop_count} triage attempts."
                    )
                    self.not_triaged.append(
                        self._ticket_row(
                            ticket, reason=NotTriagedReason.RETRY_EXHAUSTED
                        )
                    )
                    self._mark_attempted(ticket)
                    tracker.record_failure()
                except Exception:
                    tracker.trip()
                    raise
                else:
                    if isinstance(triage_result, Triaged):
                        self.triaged.append(
                            self._ticket_row(
                                ticket, **triage_result.triage.model_dump()
                            )
                        )
                        self._mark_attempted(ticket)
                    else:
                        self._record_needs_review(
                            ticket, triage_result.review_reason
                        )
                    tracker.record_success()

        results = await asyncio.gather(
            *(triage_with_limit(ticket) for ticket in pending),
            return_exceptions=True,
        )

        if tracker.tripped:
            for ticket in pending:
                if (
                    ticket_key(ticket, self.ticket_fieldnames)
                    not in self.attempted_keys
                ):
                    self.not_triaged.append(
                        self._ticket_row(
                            ticket, reason=NotTriagedReason.ABORTED
                        )
                    )

        self._sort_in_input_order()

        if self.needs_review:
            logger.warning(
                f"{len(self.needs_review)} tickets couldn't be classified and need review."
            )

        if tracker.tripped:
            self._finish_aborted(results)
