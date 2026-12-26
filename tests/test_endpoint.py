import json
import logging
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from openai import APIConnectionError

from triazh.main import app


def _make_ticket(ticket_id: str = "T01", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ticket_id": ticket_id,
        "sender": "maria.k@example.com",
        "subject": "Can't log in",
        "body": "I get invalid credentials every time I try.",
        "received_at": "2026-08-19T07:12:00Z",
    }
    return {**base, **overrides}


def _make_payload(tickets: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "event_id": "evt-1",
        "event_type": "tickets.received",
        "tickets": tickets,
    }


def _make_ok_response(
    category: str = "bug", urgency: str = "low"
) -> MagicMock:
    item = MagicMock()
    item.type = "output_text"
    output = MagicMock()
    output.type = "message"
    output.content = [item]
    response = MagicMock()
    response.output = [output]
    response.output_parsed.model_dump.return_value = {
        "category": category,
        "urgency": urgency,
    }
    return response


def _make_refusal_response() -> MagicMock:
    item = MagicMock()
    item.type = "refusal"
    output = MagicMock()
    output.type = "message"
    output.content = [item]
    response = MagicMock()
    response.output = [output]
    return response


def _configure_env(monkeypatch: pytest.MonkeyPatch, db_path: Path) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("NOTION_API_KEY", "test-notion-key")
    monkeypatch.setenv("NOTION_DATA_SOURCE_ID", "test-ds-id")
    monkeypatch.setenv("TRIAZH_API_KEY", "test-api-key")
    monkeypatch.setenv("TRIAZH_DB_PATH", str(db_path))


def _notion_response(
    status_code: int = 200,
    page_id: str | None = "notion-page-1",
    text: str = "",
) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    response.headers = {}
    response.text = text
    response.json.return_value = {"id": page_id} if page_id else {}
    return response


def test_startup_fails_loudly_without_api_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("triazh.main.load_dotenv", lambda: None)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("NOTION_API_KEY", "test-notion-key")
    monkeypatch.setenv("NOTION_DATA_SOURCE_ID", "test-ds-id")
    monkeypatch.setenv("TRIAZH_DB_PATH", str(tmp_path / "test.db"))
    with pytest.raises(KeyError, match="OPENAI_API_KEY"), TestClient(app):
        pass


@pytest.mark.parametrize(
    "missing_var", ["NOTION_API_KEY", "NOTION_DATA_SOURCE_ID"]
)
def test_startup_fails_loudly_without_notion_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing_var: str
) -> None:
    monkeypatch.setattr("triazh.main.load_dotenv", lambda: None)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("NOTION_API_KEY", "test-notion-key")
    monkeypatch.setenv("NOTION_DATA_SOURCE_ID", "test-ds-id")
    monkeypatch.delenv(missing_var, raising=False)
    monkeypatch.setenv("TRIAZH_DB_PATH", str(tmp_path / "test.db"))
    with pytest.raises(KeyError, match=missing_var), TestClient(app):
        pass


def test_post_tickets_succeeds_and_enforces_idempotency(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "test.db"
    _configure_env(monkeypatch, db_path)
    monkeypatch.setattr(
        "triazh.application.write.requests.post",
        lambda *args, **kwargs: _notion_response(200, "page-t01"),
    )

    with TestClient(app) as client:
        mock_openai = MagicMock()
        mock_openai.responses.parse = AsyncMock(
            return_value=_make_ok_response()
        )
        mock_openai.close = AsyncMock()
        app.state.client = mock_openai

        auth_headers = {"Authorization": "Bearer test-api-key"}
        resp = client.post(
            "/triazh/tickets",
            json=_make_payload([_make_ticket("T01")]),
            headers={**auth_headers, "Idempotency-Key": "req-1"},
        )
        assert resp.status_code == 202
        batch_id = resp.json()["batch_id"]
        assert batch_id

        dup = client.post(
            "/triazh/tickets",
            json=_make_payload([_make_ticket("T01")]),
            headers={**auth_headers, "Idempotency-Key": "req-1"},
        )
        assert dup.status_code == 409

    with sqlite3.connect(db_path) as conn:
        batch_row = conn.execute(
            "SELECT status, idempotency_key, counts_json FROM batches WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        ticket_row = conn.execute(
            "SELECT ticket_status, delivery_status, external_ref, "
            "category, urgency FROM tickets "
            "WHERE batch_id = ? AND ticket_id = 'T01'",
            (batch_id,),
        ).fetchone()

    assert batch_row is not None
    assert batch_row[0] == "succeeded"
    assert batch_row[1] == "req-1"
    assert json.loads(batch_row[2])["triaged"] == 1
    assert ticket_row == ("triaged", "delivered", "page-t01", "bug", "low")


def test_post_tickets_mixed_valid_invalid_and_dedupe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "test.db"
    _configure_env(monkeypatch, db_path)
    monkeypatch.setattr(
        "triazh.application.write.requests.post",
        lambda *args, **kwargs: _notion_response(200, "page-t01"),
    )

    with TestClient(app) as client:
        mock_openai = MagicMock()
        mock_openai.responses.parse = AsyncMock(
            return_value=_make_ok_response()
        )
        mock_openai.close = AsyncMock()
        app.state.client = mock_openai

        headers = {"Authorization": "Bearer test-api-key"}
        first = client.post(
            "/triazh/tickets",
            json=_make_payload(
                [_make_ticket("T01"), _make_ticket("T02", sender="bad-email")]
            ),
            headers=headers,
        )
        assert first.status_code == 202
        first_batch_id = first.json()["batch_id"]

        second = client.post(
            "/triazh/tickets",
            json=_make_payload([_make_ticket("T01")]),
            headers=headers,
        )
        assert second.status_code == 202
        second_batch_id = second.json()["batch_id"]

    with sqlite3.connect(db_path) as conn:
        first_batch = conn.execute(
            "SELECT status, counts_json FROM batches WHERE batch_id = ?",
            (first_batch_id,),
        ).fetchone()
        second_batch = conn.execute(
            "SELECT status, counts_json FROM batches WHERE batch_id = ?",
            (second_batch_id,),
        ).fetchone()
        skipped_row = conn.execute(
            "SELECT ticket_status FROM tickets WHERE batch_id = ? AND ticket_id = 'T01'",
            (second_batch_id,),
        ).fetchone()

    assert (
        first_batch is not None and first_batch[0] == "completed_with_errors"
    )
    assert json.loads(first_batch[1])["invalid"] == 1
    assert second_batch is not None and second_batch[0] == "succeeded"
    assert json.loads(second_batch[1])["skipped"] == 1
    assert skipped_row == ("skipped",)


def test_post_tickets_needs_review_and_abort_preserves_partial_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "test.db"
    _configure_env(monkeypatch, db_path)
    notion_calls: list[dict[str, Any]] = []

    def fake_notion_post(*args: Any, **kwargs: Any) -> MagicMock:
        notion_calls.append(kwargs)
        return _notion_response(200, "page-review-t01")

    monkeypatch.setattr(
        "triazh.application.write.requests.post", fake_notion_post
    )

    with TestClient(app) as client:
        app.state.settings = type(app.state.settings)(
            openai_api_key="test-key",
            system_prompt="test prompt",
            notion_api_key="test-notion-key",
            notion_data_source_id="test-ds-id",
            abort_count=1,
            stop_count=1,
            max_concurrency=1,
        )
        mock_openai = MagicMock()
        mock_openai.responses.parse = AsyncMock(
            side_effect=[
                _make_refusal_response(),
                APIConnectionError(request=MagicMock()),
            ]
        )
        mock_openai.close = AsyncMock()
        app.state.client = mock_openai

        resp = client.post(
            "/triazh/tickets",
            json=_make_payload(
                [_make_ticket("T01"), _make_ticket("T02"), _make_ticket("T03")]
            ),
            headers={"Authorization": "Bearer test-api-key"},
        )
        assert resp.status_code == 500
        batch_id = resp.json()["batch_id"]

    with sqlite3.connect(db_path) as conn:
        batch_row = conn.execute(
            "SELECT status, error, counts_json FROM batches WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        ticket_rows = conn.execute(
            "SELECT ticket_id, ticket_status, delivery_status, "
            "external_ref, review_reason FROM tickets "
            "WHERE batch_id = ? ORDER BY ticket_id",
            (batch_id,),
        ).fetchall()

    assert len(notion_calls) == 1
    assert batch_row is not None
    assert batch_row[0] == "failed"
    assert "consecutive" in batch_row[1]
    assert json.loads(batch_row[2])["needs_review"] == 1
    assert json.loads(batch_row[2])["not_triaged"] == 2
    assert ticket_rows == [
        ("T01", "needs_review", "delivered", "page-review-t01", "refusal"),
        ("T02", "not_triaged", "skipped", None, "retry_exhausted"),
        ("T03", "not_triaged", "skipped", None, "aborted"),
    ]


def test_post_tickets_count_mismatch_sets_failed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "test.db"
    _configure_env(monkeypatch, db_path)

    with TestClient(app) as client:
        mock_openai = MagicMock()
        mock_openai.responses.parse = AsyncMock(
            return_value=_make_ok_response()
        )
        mock_openai.close = AsyncMock()
        app.state.client = mock_openai

        monkeypatch.setattr(
            "triazh.api.endpoint.validate_tickets", lambda tickets: ([], [])
        )
        with caplog.at_level(logging.WARNING, logger="triazh.api.endpoint"):
            resp = client.post(
                "/triazh/tickets",
                json=_make_payload([_make_ticket("T01")]),
                headers={"Authorization": "Bearer test-api-key"},
            )

        assert resp.status_code == 500
        batch_id = resp.json()["batch_id"]

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, error FROM batches WHERE batch_id = ?", (batch_id,)
        ).fetchone()
    assert row == ("failed", "Count mismatch.")
    assert any(
        "count mismatch" in record.message.lower() for record in caplog.records
    )


def test_partial_notion_failure_returns_202_and_completed_with_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "test.db"
    _configure_env(monkeypatch, db_path)
    notion_responses = iter(
        [
            _notion_response(200, "page-t01"),
            _notion_response(500, None, text="notion down"),
        ]
    )
    monkeypatch.setattr(
        "triazh.application.write.requests.post",
        lambda *args, **kwargs: next(notion_responses),
    )

    with TestClient(app) as client:
        mock_openai = MagicMock()
        mock_openai.responses.parse = AsyncMock(
            return_value=_make_ok_response()
        )
        mock_openai.close = AsyncMock()
        app.state.client = mock_openai

        resp = client.post(
            "/triazh/tickets",
            json=_make_payload([_make_ticket("T01"), _make_ticket("T02")]),
            headers={"Authorization": "Bearer test-api-key"},
        )
        assert resp.status_code == 202
        batch_id = resp.json()["batch_id"]

        info = client.get(f"/triazh/batches/{batch_id}")
        assert info.status_code == 200
        body = info.json()
        assert body["status"] == "completed_with_errors"
        assert "1 ticket(s) failed to write to Notion." in body["error"]

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT ticket_id, delivery_status, external_ref "
            "FROM tickets WHERE batch_id = ? ORDER BY ticket_id",
            (batch_id,),
        ).fetchall()
    assert rows == [
        ("T01", "delivered", "page-t01"),
        ("T02", "failed", None),
    ]


def test_pending_write_ticket_is_written_without_retriaging_then_skipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = tmp_path / "test.db"
    _configure_env(monkeypatch, db_path)
    notion_calls: list[dict[str, Any]] = []
    notion_responses = iter(
        [
            _notion_response(500, None, text="notion down"),
            _notion_response(200, "page-t01"),
        ]
    )

    def fake_notion_post(*args: Any, **kwargs: Any) -> MagicMock:
        notion_calls.append(kwargs)
        return next(notion_responses)

    monkeypatch.setattr(
        "triazh.application.write.requests.post", fake_notion_post
    )

    with TestClient(app) as client:
        mock_openai = MagicMock()
        mock_openai.responses.parse = AsyncMock(
            return_value=_make_ok_response(category="billing", urgency="high")
        )
        mock_openai.close = AsyncMock()
        app.state.client = mock_openai
        headers = {"Authorization": "Bearer test-api-key"}

        first = client.post(
            "/triazh/tickets",
            json=_make_payload([_make_ticket("T01")]),
            headers=headers,
        )
        assert first.status_code == 202
        first_batch_id = first.json()["batch_id"]
        assert mock_openai.responses.parse.await_count == 1
        assert len(notion_calls) == 1

        second = client.post(
            "/triazh/tickets",
            json=_make_payload([_make_ticket("T01")]),
            headers=headers,
        )
        assert second.status_code == 202
        second_batch_id = second.json()["batch_id"]
        assert mock_openai.responses.parse.await_count == 1
        assert len(notion_calls) == 2

        third = client.post(
            "/triazh/tickets",
            json=_make_payload([_make_ticket("T01")]),
            headers=headers,
        )
        assert third.status_code == 202
        third_batch_id = third.json()["batch_id"]
        assert mock_openai.responses.parse.await_count == 1
        assert len(notion_calls) == 2

    retried_props = notion_calls[1]["json"]["properties"]
    assert retried_props["status"] == {"select": {"name": "triaged"}}
    assert retried_props["category"] == {"select": {"name": "billing"}}
    assert retried_props["urgency"] == {"select": {"name": "high"}}

    with sqlite3.connect(db_path) as conn:
        first_batch = conn.execute(
            "SELECT counts_json FROM batches WHERE batch_id = ?",
            (first_batch_id,),
        ).fetchone()
        second_batch = conn.execute(
            "SELECT status, counts_json FROM batches WHERE batch_id = ?",
            (second_batch_id,),
        ).fetchone()
        third_batch = conn.execute(
            "SELECT status, counts_json FROM batches WHERE batch_id = ?",
            (third_batch_id,),
        ).fetchone()
        second_row = conn.execute(
            "SELECT ticket_status, delivery_status, external_ref, "
            "category, urgency FROM tickets "
            "WHERE batch_id = ? AND ticket_id = 'T01'",
            (second_batch_id,),
        ).fetchone()
        third_row = conn.execute(
            "SELECT ticket_status, delivery_status, external_ref "
            "FROM tickets WHERE batch_id = ? AND ticket_id = 'T01'",
            (third_batch_id,),
        ).fetchone()

    assert first_batch is not None
    assert json.loads(first_batch[0])["triaged"] == 1
    assert second_batch is not None and second_batch[0] == "succeeded"
    assert json.loads(second_batch[1])["triaged"] == 1
    assert json.loads(second_batch[1])["skipped"] == 0
    assert second_row == (
        "triaged",
        "delivered",
        "page-t01",
        "billing",
        "high",
    )
    assert third_batch is not None and third_batch[0] == "succeeded"
    assert json.loads(third_batch[1])["skipped"] == 1
    assert json.loads(third_batch[1])["triaged"] == 0
    assert third_row == ("skipped", "skipped", None)
