import json
import os
import uuid

import requests
from dotenv import load_dotenv


def send_test_event() -> None:
    """Send a sample ticket batch event to the local triazh endpoint."""
    load_dotenv()
    api_key = os.getenv("TRIAZH_API_KEY")
    if not api_key:
        raise RuntimeError("TRIAZH_API_KEY environment variable is not set.")

    url = "http://127.0.0.1:8000/triazh/tickets"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Idempotency-Key": str(uuid.uuid4()),
    }
    payload = {
        "event_id": f"evt-{uuid.uuid4()}",
        "event_type": "test_tickets",
        "tickets": [
            {
                "ticket_id": "T01",
                "sender": "maria.k@example.com",
                "subject": "Can't log in",
                "body": "I get invalid credentials every time I try.",
                "received_at": "2026-08-19T07:12:00Z",
            },
            {
                "ticket_id": "T02",
                "sender": "alex.p@example.com",
                "subject": "Double charge on invoice",
                "body": "My card was billed twice for the July renewal.",
                "received_at": "2026-08-19T07:15:00Z",
            },
        ],
    }

    response = requests.post(url, json=payload, headers=headers, timeout=30)
    print(f"Status: {response.status_code}")
    print(f"Headers: {dict(response.headers)}")
    try:
        body = json.dumps(response.json(), indent=2)
    except ValueError:
        body = response.text
    print(f"Body:\n{body}")


if __name__ == "__main__":
    send_test_event()
