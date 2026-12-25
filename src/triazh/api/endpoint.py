import logging
import os
import secrets
import sqlite3
from http import HTTPStatus
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from triazh.api.schema import (
    BatchAcceptedResponse,
    BatchInfoResponse,
    EventSchema,
)
from triazh.application.batch_init import initialize_batch
from triazh.application.batch_service import run_batch_triage
from triazh.application.manifest import RunStatus
from triazh.application.validate import validate_tickets
from triazh.database.database import get_batch, has_idempotency_key

logger = logging.getLogger(__name__)

router = APIRouter()

security = HTTPBearer(auto_error=False)


def _is_authorized(
    credentials: HTTPAuthorizationCredentials | None,
) -> bool:
    """Verify the Bearer token against TRIAZH_API_KEY."""
    expected_key = os.getenv("TRIAZH_API_KEY")
    if credentials is None or not expected_key:
        return False
    return secrets.compare_digest(credentials.credentials, expected_key)


def validate_batch_size(
    request: Request,
    data: EventSchema,
) -> EventSchema:
    """Enforce settings.max_batch_size during request validation."""
    max_size = request.app.state.settings.max_batch_size
    if len(data.tickets) > max_size:
        raise RequestValidationError(
            [
                {
                    "type": "too_long",
                    "loc": ("body", "tickets"),
                    "msg": (
                        f"Batch size {len(data.tickets)} exceeds "
                        f"max_batch_size ({max_size})."
                    ),
                    "input": len(data.tickets),
                }
            ]
        )
    return data


@router.post(
    "/tickets",
    status_code=HTTPStatus.ACCEPTED,
    response_model=BatchAcceptedResponse,
)
async def process_tickets(
    request: Request,
    data: Annotated[EventSchema, Depends(validate_batch_size)],
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(security)
    ],
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key")
    ] = None,
) -> JSONResponse:
    """Validate, deduplicate, triage, and persist a batch of tickets."""
    if not _is_authorized(credentials):
        return JSONResponse(
            status_code=HTTPStatus.UNAUTHORIZED,
            content={"detail": "Invalid authentication token."},
        )

    settings = request.app.state.settings
    semaphore = request.app.state.semaphore
    client = request.app.state.client
    db_path = request.app.state.db_path

    if idempotency_key is not None and has_idempotency_key(
        db_path, idempotency_key
    ):
        return JSONResponse(
            status_code=HTTPStatus.CONFLICT,
            content={"detail": "Duplicate idempotency key."},
        )

    try:
        manifest = initialize_batch(
            db_path=db_path,
            settings=settings,
            data=data,
            scheme=request.url.scheme,
            idempotency_key=idempotency_key,
        )
    except sqlite3.IntegrityError:
        return JSONResponse(
            status_code=HTTPStatus.CONFLICT,
            content={"detail": "Duplicate idempotency key."},
        )

    result = await run_batch_triage(
        db_path=db_path,
        settings=settings,
        semaphore=semaphore,
        client=client,
        data=data,
        manifest=manifest,
        validate_fn=validate_tickets,
        log=logger,
    )

    if result.status == RunStatus.FAILED:
        return JSONResponse(
            status_code=HTTPStatus.INTERNAL_SERVER_ERROR,
            content={"batch_id": result.batch_id, "detail": result.error},
        )

    return JSONResponse(
        status_code=HTTPStatus.ACCEPTED,
        content={"batch_id": result.batch_id},
    )


@router.get("/batches/{id}", response_model=BatchInfoResponse)
async def return_batch_info(id: str, request: Request) -> BatchInfoResponse:
    """Return stored metadata and status for a single batch."""
    batch = get_batch(request.app.state.db_path, id)
    if batch is None:
        raise HTTPException(
            status_code=HTTPStatus.NOT_FOUND,
            detail="Batch not found.",
        )
    return BatchInfoResponse(**batch)
