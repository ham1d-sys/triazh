import argparse
import json
import os
import uuid
from typing import Any

import requests
from dotenv import load_dotenv

BASE_URL = "http://127.0.0.1:8000/triazh"


def _print_response(response: requests.Response) -> None:
    """Print HTTP status, headers, and formatted response body."""
    print(f"Status: {response.status_code}")
    print(f"Headers: {dict(response.headers)}")
    try:
        body = json.dumps(response.json(), indent=2)
    except ValueError:
        body = response.text
    print(f"Body:\n{body}")


def send_test_event() -> None:
    """Send a sample ticket batch event to the local Triazh endpoint."""
    load_dotenv()
    api_key = os.getenv("TRIAZH_API_KEY")
    if not api_key:
        raise RuntimeError("TRIAZH_API_KEY environment variable is not set.")

    url = f"{BASE_URL}/tickets"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "Idempotency-Key": str(uuid.uuid4()),
    }
    payload: dict[str, Any] = {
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
    _print_response(response)


def get_batch_info(batch_id: str) -> None:
    """Fetch batch metadata and status from the local Triazh endpoint."""
    url = f"{BASE_URL}/batches/{batch_id}"
    response = requests.get(url, timeout=30)
    _print_response(response)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for selecting GET or POST request."""
    parser = argparse.ArgumentParser(
        description="Send a GET or POST request to the Triazh API."
    )
    parser.add_argument(
        "method",
        type=str.upper,
        choices=["GET", "POST"],
        help="HTTP method to execute (GET or POST).",
    )
    parser.add_argument(
        "--batch-id",
        help="Batch ID to query when using GET.",
    )
    args = parser.parse_args(argv)
    if args.method == "GET" and not args.batch_id:
        parser.error("--batch-id is required when method is GET.")
    return args


def main(argv: list[str] | None = None) -> None:
    """Run the selected request against the local Triazh endpoint."""
    args = parse_args(argv)
    if args.method == "POST":
        send_test_event()
    else:
        get_batch_info(args.batch_id)


if __name__ == "__main__":
    main()
