import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from triazh.application.settings import Settings
from triazh.main import app


def _make_ticket(ticket_id: str = "T01") -> dict[str, Any]:
    return {
        "ticket_id": ticket_id,
        "sender": "maria.k@example.com",
        "subject": "Can't log in",
        "body": "I get invalid credentials every time I try.",
        "received_at": "2026-08-19T07:12:00Z",
    }


def _make_payload(count: int) -> dict[str, Any]:
    return {
        "event_id": "evt-1",
        "event_type": "tickets.received",
        "tickets": [_make_ticket(f"T{i:02d}") for i in range(count)],
    }


def _make_ok_response() -> MagicMock:
    item = MagicMock()
    item.type = "output_text"
    output = MagicMock()
    output.type = "message"
    output.content = [item]
    response = MagicMock()
    response.output = [output]
    response.output_parsed.model_dump.return_value = {
        "category": "bug",
        "urgency": "low",
    }
    return response


def _configure_env(monkeypatch: pytest.MonkeyPatch, db_path: Path) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("TRIAZH_API_KEY", "test-api-key")
    monkeypatch.setenv("TRIAZH_DB_PATH", str(db_path))


def _mock_openai_client() -> MagicMock:
    client = MagicMock()
    client.responses.parse = AsyncMock(return_value=_make_ok_response())
    client.close = AsyncMock()
    return client


@pytest.mark.parametrize(
    ("batch_size", "expected_status"),
    [(0, 422), (1, 202), (3, 202), (4, 422)],
)
def test_post_tickets_batch_size_limits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    batch_size: int,
    expected_status: int,
) -> None:
    _configure_env(monkeypatch, tmp_path / "test.db")
    monkeypatch.setenv("TRIAZH_MAX_BATCH_SIZE", "3")

    with TestClient(app) as client:
        app.state.client = _mock_openai_client()
        resp = client.post(
            "/triazh/tickets",
            json=_make_payload(batch_size),
            headers={"Authorization": "Bearer test-api-key"},
        )
        assert resp.status_code == expected_status


def test_get_batch_info_found_and_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _configure_env(monkeypatch, tmp_path / "test.db")

    with TestClient(app) as client:
        app.state.client = _mock_openai_client()
        missing = client.get("/triazh/batches/does-not-exist")
        assert missing.status_code == 404

        post_resp = client.post(
            "/triazh/tickets",
            json=_make_payload(1),
            headers={
                "Authorization": "Bearer test-api-key",
                "Idempotency-Key": "idem-get-1",
            },
        )
        assert post_resp.status_code == 202
        batch_id = post_resp.json()["batch_id"]

        found = client.get(f"/triazh/batches/{batch_id}")
        assert found.status_code == 200
        body = found.json()
        assert set(body.keys()) == {
            "batch_id",
            "idempotency_key",
            "status",
            "started_at",
            "finished_at",
            "prompt_sha256",
            "git_sha",
            "release",
            "config_json",
            "counts_json",
            "error",
        }
        assert body["batch_id"] == batch_id
        assert body["idempotency_key"] == "idem-get-1"
        assert body["status"] == "succeeded"
        assert body["finished_at"] is not None
        assert body["error"] is None
        assert json.loads(body["counts_json"])["triaged"] == 1


def test_settings_hides_api_key_and_guards_empty_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="system_prompt"):
        Settings(openai_api_key="secret-key", system_prompt="   ")

    monkeypatch.setenv("OPENAI_API_KEY", "secret-key")
    monkeypatch.setenv("TRIAZH_MAX_BATCH_SIZE", "25")
    monkeypatch.setenv("TRIAZH_MAX_CONCURRENCY", "8")
    monkeypatch.setenv("TRIAZH_API_TIMEOUT_SECONDS", "15")

    loaded = Settings.from_environment()
    assert "secret-key" not in repr(loaded)
    assert loaded.max_batch_size == 25
    assert loaded.max_concurrency == 8
    assert loaded.api_timeout_seconds == 15
