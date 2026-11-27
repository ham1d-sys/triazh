import csv
import logging
import os
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from openai import APIConnectionError, AsyncOpenAI, InternalServerError, RateLimitError

from triazh.hashing import sha256_file, sha256_text, ticket_key
from triazh.manifest import (
    CodeInfo,
    ConfigInfo,
    CountsInfo,
    InputInfo,
    Manifest,
    RunMode,
    get_git_sha,
    get_release_tag,
    is_dirty,
    write_manifest,
)
from triazh.schema import TriageSchema
from triazh.ticket_io import generate_run_dir, load_support_tickets, write_tickets
from triazh.triage import TriageAborted, TriageProcessor
from triazh.validate import TicketValidator

logger = logging.getLogger(__name__)

MANIFEST_VERSION = 1

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
INPUT_PATH = PROJECT_ROOT / "data" / "input"
OUTPUT_PATH = PROJECT_ROOT / "data" / "output"


@dataclass(frozen=True)
class Settings:
    openai_api_key: str
    system_prompt: str
    model: str = "gpt-5.6-luna"
    max_concurrency: int = 5
    abort_count: int = 5
    initial_wait: int = 1
    max_wait: int = 10
    stop_count: int = 6
    api_timeout_seconds: int = 10
    llm_ticket_fields: tuple[str, ...] = ("sender", "subject", "body")
    retry_exceptions: tuple[type[BaseException], ...] = (
        APIConnectionError, RateLimitError, InternalServerError)

    @classmethod
    def from_environment(cls):
        return cls(
            openai_api_key=os.environ["OPENAI_API_KEY"],
            model=os.getenv("TRIAZH_MODEL", cls.model),
            system_prompt=(Path(__file__).resolve().parent.parent.parent /
                           "system_prompt.md").read_text(encoding="utf-8").strip()
        )


@dataclass(frozen=True)
class TicketSchema:
    fieldnames: tuple[str, ...]
    timestamp_format: str


@dataclass
class RunResults:
    invalid: list[dict[str, str]]
    needs_review: list[dict[str, str]]
    triaged: list[dict[str, str]]
    unattempted: list[dict[str, str]]


TICKET_SCHEMA = TicketSchema(
    fieldnames=("ticket_id", "sender", "subject", "body", "received_at"),
    timestamp_format="%Y-%m-%d %H:%M:%S",
)


def load_triaged_keys() -> set[tuple[str, str]]:
    """Collect ticket keys (id + content hash) from triaged.csv files in past run directories."""
    triaged_keys: set[tuple[str, str]] = set()

    for triaged_file_path in OUTPUT_PATH.glob("*/triaged.csv"):
        with open(
            triaged_file_path,
            encoding="UTF-8",
            newline="",
        ) as triaged_file:
            triaged_keys.update(
                ticket_key(ticket, TICKET_SCHEMA.fieldnames)
                for ticket in csv.DictReader(triaged_file)
            )

    return triaged_keys


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_error(manifest: Manifest, status: str, error: Exception) -> None:
    """Mark the run with a status and the error that caused it."""
    manifest.status = status
    manifest.error = f"{type(error).__name__}: {error}"
    logger.warning("%s. Run %s.", manifest.error, status)


def validate_tickets(tickets: list[dict[str, str]]) -> TicketValidator:
    validator = TicketValidator(tickets, TICKET_SCHEMA)
    validator.check_expected_fields_present_and_non_empty()
    validator.check_ticket_unique()
    validator.check_body_in_valid_tickets_gte_3_chars()
    validator.check_valid_received_at_timestamp()
    validator.check_valid_sender()
    validator.cleanup_tickets()
    return validator


def write_outputs(run_path: Path, results: RunResults) -> None:
    fieldnames = TICKET_SCHEMA.fieldnames
    triage_fields = tuple(TriageSchema.model_fields)
    outputs = (
        ("invalid_tickets.csv", results.invalid, ("reason",)),
        ("needs_review.csv", results.needs_review, ("reason",)),
        ("triaged.csv", results.triaged, triage_fields),
        ("unattempted.csv", results.unattempted, ()),
    )
    for filename, rows, extra_fields in outputs:
        write_tickets(rows, fieldnames, run_path, filename, extra_fields)


async def run_pipeline(mode: RunMode, input_path: Path) -> str:
    """Run the pipeline on one input file and return the run's final status."""
    settings = Settings.from_environment()
    start_time = utc_now_iso()
    run_id = start_time.replace(":", "-") + "_" + uuid.uuid4().hex
    run_path = generate_run_dir(OUTPUT_PATH, run_id)

    manifest_state = Manifest(
        manifest_version=MANIFEST_VERSION,
        run_id=run_id,
        status="running",
        mode=mode,
        started_at=start_time,
        code=CodeInfo(
            git_sha=get_git_sha(PROJECT_ROOT),
            release=get_release_tag(PROJECT_ROOT),
            dirty=is_dirty(PROJECT_ROOT),
        ),
        config=ConfigInfo(
            model=settings.model,
            prompt_sha256=sha256_text(settings.system_prompt),
            abort_count=settings.abort_count,
            max_concurrency=settings.max_concurrency,
        ),
        input=InputInfo(
            path=str(input_path),
            sha256=sha256_file(input_path),
        ),
    )
    write_manifest(run_path, manifest_state)

    support_tickets = []
    validator = None
    triage_processor = None

    try:
        client = AsyncOpenAI(api_key=settings.openai_api_key,
                             timeout=settings.api_timeout_seconds, max_retries=0)
        support_tickets = load_support_tickets(input_path)
        triaged_keys = load_triaged_keys() if mode == "production" else set()

        validator = validate_tickets(support_tickets)
        triage_processor = TriageProcessor(settings,
                                           client,
                                           validator.tickets,
                                           TICKET_SCHEMA.fieldnames,
                                           triaged_keys,
                                           )
        await triage_processor.triage_tickets()

    except TriageAborted as error:
        record_error(manifest_state, "aborted", error)
    except Exception as error:
        record_error(manifest_state, "failed", error)

    finally:
        results = RunResults(
            invalid=list(validator.invalid_tickets.values()
                         ) if validator else [],
            needs_review=triage_processor.needs_review if triage_processor else [],
            triaged=triage_processor.triaged if triage_processor else [],
            unattempted=triage_processor.unattempted if triage_processor else [],
        )
        counts = CountsInfo(
            loaded=len(support_tickets),
            invalid=len(results.invalid),
            skipped=triage_processor.skipped if triage_processor else 0,
            triaged=len(results.triaged),
            needs_review=len(results.needs_review),
            unattempted=len(results.unattempted),
        )
        manifest_state.counts = counts
        manifest_state.needs_review_breakdown = dict(
            Counter(ticket["reason"] for ticket in results.needs_review)
        )

        accounted = (
            counts.invalid
            + counts.skipped
            + counts.triaged
            + counts.needs_review
            + counts.unattempted
        )
        if manifest_state.status != "failed" and accounted != counts.loaded:
            logger.warning(
                "Count mismatch: loaded %d tickets but accounted for %d tickets.",
                counts.loaded,
                accounted,
            )
            manifest_state.status = "failed"
            manifest_state.error = "Count mismatch."

        try:
            write_outputs(run_path, results)
        except OSError as error:
            record_error(manifest_state, "failed", error)

        if manifest_state.status == "running":
            manifest_state.status = "completed"

        manifest_state.finished_at = utc_now_iso()
        write_manifest(run_path, manifest_state)

    return manifest_state.status
